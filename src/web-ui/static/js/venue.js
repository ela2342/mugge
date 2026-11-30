/**
 * US-113 Phase 4 — Venue selection + audio gate controls.
 *
 * Adds to the Config tab:
 *   - Venue dropdown (from list_venues RPC via REST)
 *   - Venue detail display (gains, delays, coefficients per channel)
 *   - Apply button (calls set_venue)
 *   - Gate open/close controls with safety confirmation
 *   - Gate status indicator
 *
 * Data flow:
 *   venue.js -> /api/v1/venue/* -> venue_routes.py -> GraphManager RPC
 */

"use strict";

(function () {

    var currentVenue = null;   // active venue name
    var gateOpen = false;      // drives the Open/Close buttons
    // What the server says (gate.state on /ws/system): "open", "closed" or
    // "unknown"; null until the first reading. UX: unknown (and no reading
    // yet) shows UNKNOWN in red, a running mute sweep shows MUTING in red,
    // both as the gate banner does.
    var serverState = null;
    var muting = false;
    // After this tab's own Open/Close, a /ws/system reading taken just before
    // GM applied it must not flip the indicator back (GM is polled ~0.5 s).
    var OWN_ACTION_HOLD_MS = 1500;
    var holdUntil = 0;
    var hasPending = false;

    // -- Helpers --

    function setStatus(id, text, cssClass) {
        var el = document.getElementById(id);
        if (!el) return;
        el.textContent = text;
        el.className = cssClass ? ("cfg-status " + cssClass) : "cfg-status";
    }

    function multToDb(mult) {
        if (mult <= 0) return "-INF";
        var db = 20 * Math.log10(mult);
        if (db <= -100) return "-INF";
        return db.toFixed(1);
    }

    // -- Gate UI update --

    function updateGateUI() {
        var indicator = document.getElementById("gate-indicator");
        var venueLabel = document.getElementById("gate-venue-label");
        var openBtn = document.getElementById("gate-open-btn");
        var closeBtn = document.getElementById("gate-close-btn");

        if (indicator) {
            if (muting) {
                indicator.textContent = "MUTING";
                indicator.className = "gate-indicator gate-closed c-danger";
            } else if (serverState === "unknown" || serverState === null) {
                indicator.textContent = "UNKNOWN";
                indicator.className = "gate-indicator gate-closed c-danger";
            } else {
                indicator.textContent = gateOpen ? "OPEN" : "CLOSED";
                indicator.className = "gate-indicator " + (gateOpen ? "gate-open" : "gate-closed");
            }
        }
        if (venueLabel) {
            venueLabel.textContent = currentVenue
                ? ("Venue: " + currentVenue)
                : "No venue loaded";
        }
        if (openBtn) {
            openBtn.disabled = gateOpen || !currentVenue;
        }
        if (closeBtn) {
            closeBtn.disabled = !gateOpen;
        }
    }

    // -- Venue detail display --

    function renderVenueDetail(data) {
        var container = document.getElementById("venue-detail");
        if (!container) return;

        if (!data || !data.channels) {
            container.innerHTML = "";
            return;
        }

        var html = '<div class="venue-detail-name">' + escHtml(data.name) + '</div>';
        if (data.description) {
            html += '<div class="venue-detail-desc">' + escHtml(data.description) + '</div>';
        }
        html += '<table class="venue-channel-table">';
        html += '<tr><th>Ch</th><th>Gain</th><th>Delay</th><th>Coefficients</th></tr>';

        for (var i = 0; i < data.channels.length; i++) {
            var ch = data.channels[i];
            var dbStr = multToDb(ch.gain_mult) + " dB";
            html += '<tr>';
            html += '<td class="venue-ch-key">' + escHtml(ch.key) + '</td>';
            html += '<td class="venue-ch-gain">' + escHtml(dbStr) + '</td>';
            html += '<td class="venue-ch-delay">' + ch.delay_ms.toFixed(1) + ' ms</td>';
            html += '<td class="venue-ch-coeff">' + escHtml(ch.coefficients) + '</td>';
            html += '</tr>';
        }
        html += '</table>';
        container.innerHTML = html;
    }

    function escHtml(str) {
        var div = document.createElement("div");
        div.appendChild(document.createTextNode(str));
        return div.innerHTML;
    }

    // -- API calls --

    function fetchVenueList() {
        fetch("/api/v1/venue/list")
            .then(function (r) {
                if (!r.ok) throw new Error("HTTP " + r.status);
                return r.json();
            })
            .then(function (data) {
                var sel = document.getElementById("venue-select");
                if (!sel) return;

                // Keep the placeholder option
                sel.innerHTML = '<option value="">-- select venue --</option>';
                var venues = data.venues || [];
                for (var i = 0; i < venues.length; i++) {
                    var opt = document.createElement("option");
                    opt.value = venues[i].name;
                    opt.textContent = venues[i].display_name || venues[i].name;
                    sel.appendChild(opt);
                }

                // Pre-select current venue if one is active
                if (currentVenue) {
                    sel.value = currentVenue;
                }
            })
            .catch(function (err) {
                setStatus("venue-status", "Failed to load venues: " + err.message, "c-danger");
            });
    }

    function fetchGateStatus() {
        fetch("/api/v1/venue/current")
            .then(function (r) {
                if (!r.ok) throw new Error("HTTP " + r.status);
                return r.json();
            })
            .then(function (data) {
                currentVenue = data.venue || null;
                gateOpen = data.gate_open || false;
                hasPending = data.has_pending_gains || false;
                updateGateUI();

                // Pre-select current venue in dropdown
                var sel = document.getElementById("venue-select");
                if (sel && currentVenue) {
                    sel.value = currentVenue;
                }
            })
            .catch(function (err) {
                setStatus("gate-status", "Failed to get gate status: " + err.message, "c-danger");
            });
    }

    function fetchVenueDetail(name) {
        if (!name) {
            renderVenueDetail(null);
            return;
        }
        fetch("/api/v1/venue/detail?name=" + encodeURIComponent(name))
            .then(function (r) {
                if (!r.ok) throw new Error("HTTP " + r.status);
                return r.json();
            })
            .then(function (data) {
                renderVenueDetail(data);
            })
            .catch(function (err) {
                setStatus("venue-status", "Failed to load detail: " + err.message, "c-danger");
                renderVenueDetail(null);
            });
    }

    function applyVenue() {
        var sel = document.getElementById("venue-select");
        var name = sel ? sel.value : "";
        if (!name) return;

        setStatus("venue-status", "Loading venue...", "c-warning");
        var applyBtn = document.getElementById("venue-apply-btn");
        if (applyBtn) applyBtn.disabled = true;

        fetch("/api/v1/venue/select", {
            method: "POST",
            headers: {"Content-Type": "application/json"},
            body: JSON.stringify({venue: name})
        })
            .then(function (r) { return r.json(); })
            .then(function (data) {
                if (data.ok) {
                    currentVenue = name;
                    gateOpen = data.gate_open || false;
                    hasPending = data.has_pending_gains || false;
                    updateGateUI();
                    setStatus("venue-status", "Venue '" + name + "' loaded", "c-safe");
                    fetchVenueDetail(name);
                    gainsChanged();
                } else {
                    setStatus("venue-status", "Error: " + (data.detail || data.error || "unknown"), "c-danger");
                }
                if (applyBtn) applyBtn.disabled = false;
            })
            .catch(function (err) {
                setStatus("venue-status", "Request failed: " + err.message, "c-danger");
                if (applyBtn) applyBtn.disabled = false;
            });
    }

    function openGate() {
        // Safety confirmation dialog
        var msg = "Open the audio gate?\n\n" +
            "This will apply venue gains to the signal chain. " +
            "Ensure amplifiers are at safe levels before proceeding.\n\n" +
            "Venue: " + (currentVenue || "none");
        if (!window.confirm(msg)) return;

        openRefusalShown = false;
        setStatus("gate-status", "Opening gate...", "c-warning");
        var openBtn = document.getElementById("gate-open-btn");
        if (openBtn) openBtn.disabled = true;

        fetch("/api/v1/venue/gate/open", {
            method: "POST",
            headers: {"Content-Type": "application/json"},
            body: "{}"
        })
            .then(function (r) { return r.json(); })
            .then(function (data) {
                if (data.ok) {
                    gateOpen = true;
                    holdUntil = Date.now() + OWN_ACTION_HOLD_MS;
                    updateGateUI();
                    setStatus("gate-status", "Gate opened", "c-safe");
                    gainsChanged();
                } else if (data.error === "limiter_missing" ||
                           data.error === "limiter_mismatch") {
                    // UX r2 b8717e63 states 2/3: the server's words, which
                    // name the speaker; the status-bar chips turn red.
                    setStatus("gate-status", data.detail, "c-danger");
                    if (openBtn) openBtn.disabled = false;
                } else if (OPEN_REFUSED[data.error]) {
                    // F-439 W8 (UX 428b03d6, fff8391d): keyed on the exact
                    // code; the button stays usable, no auto-retry.
                    setStatus("gate-status", OPEN_REFUSED[data.error], "c-danger");
                    openRefusalShown = true;
                    if (openBtn) openBtn.disabled = false;
                } else {
                    setStatus("gate-status", "Error: " + (data.detail || data.error || "unknown"), "c-danger");
                    if (openBtn) openBtn.disabled = false;
                }
            })
            .catch(function (err) {
                setStatus("gate-status", "Request failed: " + err.message, "c-danger");
                if (openBtn) openBtn.disabled = false;
            });
    }

    // F-439 W8a/W8b: Open Gate refused (409) during a mute sweep, or after a
    // mute that was not verified (and F-320 E: GM still confirming every
    // gain at 0).  Only these codes, from this endpoint.
    var OPEN_REFUSED = {
        // F-320 E (UX r1 74edd8a7): GM is confirming every gain at 0.
        gate_state_unknown: "Not opened: the system is still checking that " +
            "every output is at 0 (normally a few seconds after a start). " +
            "Try again in a moment.",
        mute_in_progress: "Open Gate refused: a mute is still running. Wait " +
            "until it finishes, then try again.",
        mute_unverified: "Open Gate refused: the last mute could not be " +
            "confirmed, so outputs may still be live. Press MUTE until it " +
            "succeeds, then open the gate. If MUTE keeps failing, turn the " +
            "amps and IEM/headphone feeds off."
    };
    var openRefusalShown = false;
    var lastCloseReason = null;

    // W8: the refusal text stays until the next Open Gate or a good MUTE.
    document.addEventListener("pi-audio-mute", function (ev) {
        if (openRefusalShown && ev.detail && ev.detail.ok === true) {
            openRefusalShown = false;
            setStatus("gate-status", "", "");
        }
    });

    function closeGate() {
        openRefusalShown = false;  // replaced by the Close Gate outcome
        setStatus("gate-status", "Closing gate...", "c-warning");
        var closeBtn = document.getElementById("gate-close-btn");
        if (closeBtn) closeBtn.disabled = true;

        fetch("/api/v1/venue/gate/close", {
            method: "POST",
            headers: {"Content-Type": "application/json"},
            body: "{}"
        })
            .then(function (r) { return r.json(); })
            .then(function (data) {
                if (data.ok) {
                    gateOpen = false;
                    holdUntil = Date.now() + OWN_ACTION_HOLD_MS;
                    updateGateUI();
                    setStatus("gate-status", "Gate closed", "c-safe");
                    reportMute(true);
                    gainsChanged();
                } else {
                    closeGateFailed(data);
                }
            })
            .catch(function () {
                closeGateFailed(null);
            });
    }

    // F-439 W3 (UX 16265b4e): failure text keyed by the error code.  The
    // button stays usable, because the text says to press it again.
    var CLOSE_RETRY = " Press Close Gate or MUTE again. If it fails again, " +
        "turn the amps and IEM/headphone feeds off.";

    function closeGateFailed(data) {
        var text;
        if (data && data.error === "mute_unverified") {
            var zeroed = data.zeroed || [];
            var open = (data.channels || []).filter(function (ch) {
                return zeroed.indexOf(ch) < 0;
            });
            text = "Close Gate FAILED: could not confirm all outputs at zero" +
                (open.length ? " (not confirmed: " + open.join(", ") + ")" : "") +
                "." + CLOSE_RETRY;
        } else {
            // close_gate_failed, any other error, or no answer at all
            text = "Close Gate FAILED: gate could not be closed. Outputs may " +
                "still be live." + CLOSE_RETRY;
        }
        setStatus("gate-status", text, "c-danger");
        var closeBtn = document.getElementById("gate-close-btn");
        if (closeBtn) closeBtn.disabled = false;
        reportMute(false);
    }

    // UX (WS-A, owner-found): the applied gains changed on the server; the
    // Config tab re-reads them (never a stale "-inf").
    function gainsChanged() {
        document.dispatchEvent(new CustomEvent("pi-audio-gains-changed"));
    }

    function reportMute(ok) {
        // gate-banner.js shows MUTE FAILED until a mute succeeds (W1/W2)
        document.dispatchEvent(new CustomEvent("pi-audio-mute",
            { detail: { ok: ok } }));
    }

    // -- Event binding --

    function bindEvents() {
        var sel = document.getElementById("venue-select");
        if (sel) {
            sel.addEventListener("change", function () {
                var name = sel.value;
                var applyBtn = document.getElementById("venue-apply-btn");
                if (applyBtn) applyBtn.disabled = !name;

                // Show detail preview on selection change
                fetchVenueDetail(name);
            });
        }

        var applyBtn = document.getElementById("venue-apply-btn");
        if (applyBtn) {
            applyBtn.addEventListener("click", applyVenue);
        }

        var openBtn = document.getElementById("gate-open-btn");
        if (openBtn) {
            openBtn.addEventListener("click", openGate);
        }

        var closeBtn = document.getElementById("gate-close-btn");
        if (closeBtn) {
            closeBtn.addEventListener("click", closeGate);
        }
    }

    // -- View lifecycle --

    function onShow() {
        fetchVenueList();
        fetchGateStatus();
    }

    // -- Register as part of the config view --
    // venue.js loads after config.js, so the "config" view is already
    // registered. We wrap its onShow to also fetch venue/gate data.

    PiAudio.registerGlobalConsumer("venue-config", {
        init: function () {
            bindEvents();
        },
        onSystem: function (data) {
            var gate = data && data.gate;
            if (!gate) return;
            // The gate STATE (open/closed/unknown) on every /ws/system message,
            // as the gate banner and the MUTE button use it: a gate change made
            // anywhere else (the API, another tab, the status-bar MUTE, GM's
            // watchdog / standby / gain-integrity close) reaches this tab too.
            var st = gate.state === "open" || gate.state === "closed" ?
                gate.state : "unknown";
            var nowMuting = gate.mute_in_progress === true;
            var held = Date.now() < holdUntil;
            var differs = st !== "unknown" && (st === "open") !== gateOpen && !held;
            if (differs || st !== serverState || nowMuting !== muting) {
                serverState = st;
                muting = nowMuting;
                if (differs) {
                    gateOpen = st === "open";
                    if (gateOpen && gate.venue) currentVenue = gate.venue;
                }
                updateGateUI();
            }
            // F-320 E c2 (AE): GM closed (kept closed) the gate on its own
            // after a closed-gate gain; its reason shows in the state line
            // until the next open.
            var cr = gate.close_reason || null;
            if (cr !== lastCloseReason) {
                lastCloseReason = cr;
                if (cr) setStatus("gate-status", "Gate closed: " + cr, "c-warning");
            }
            // Gate events (if ever forwarded) also give a close reason.
            var type = gate.type || gate.event;
            if (type === "gate_opened") {
                gateOpen = true;
                currentVenue = gate.venue || currentVenue;
                updateGateUI();
            } else if (type === "gate_closed") {
                gateOpen = false;
                updateGateUI();
                if (gate.reason && gate.reason !== "close_gate RPC") {
                    setStatus("gate-status",
                        "Gate closed: " + gate.reason, "c-warning");
                }
            }
        }
    });

    // Wrap the config view's onShow so venue data is fetched when the
    // Config tab becomes visible. This runs after config.js has already
    // registered the "config" view via PiAudio.registerView().
    (function wrapConfigOnShow() {
        // Access the internal view registry via the switchView mechanism:
        // PiAudio doesn't expose views directly, so we use a one-time
        // MutationObserver on the config view div to detect when it
        // becomes active (gets the "active" class).
        var configDiv = document.getElementById("view-config");
        if (!configDiv) {
            // DOM not ready yet — defer
            document.addEventListener("DOMContentLoaded", wrapConfigOnShow);
            return;
        }
        var observer = new MutationObserver(function (mutations) {
            for (var i = 0; i < mutations.length; i++) {
                if (mutations[i].attributeName === "class" &&
                    configDiv.classList.contains("active")) {
                    onShow();
                    return;
                }
            }
        });
        observer.observe(configDiv, { attributes: true });

        // Also fire if config is already the active view
        if (configDiv.classList.contains("active")) {
            onShow();
        }
    })();

})();
