/**
 * US-113 Phase 4 — Venue selection + audio gate controls.
 *
 * Adds to the Config tab:
 *   - Venue dropdown (from list_venues RPC via REST)
 *   - Venue detail display (gains, delays, coefficients per channel)
 *   - Apply button (calls set_venue)
 *   - F-609 (UX r1 0fa7ae34): a read-only Output line. The one output
 *     control (MUTE / "MUTED · Apply venue levels…") is in the status bar
 *     (output-control.js); this tab has no gate buttons.
 *
 * Data flow:
 *   venue.js -> /api/v1/venue/* -> venue_routes.py -> GraphManager RPC
 */

"use strict";

(function () {

    var currentVenue = null;   // active venue name
    // What the server says (gate.state on /ws/system): "open", "closed" or
    // "unknown"; null until the first reading. Unknown (and no reading yet)
    // shows UNKNOWN in red, a running mute sweep MUTING in red, as the gate
    // banner does.
    var serverState = null;
    var muting = false;
    var closeReason = null;    // GM's close reason (F-320 E c2)
    var watchdogMissing = null; // the safety mute's missing nodes, or null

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

    // -- Output line (read-only, F-609) --

    function outputLine() {
        var venue = currentVenue ? "venue " + currentVenue : "no venue loaded";
        if (muting) {
            return { text: "MUTING… · " + venue, cls: "c-danger" };
        }
        if (serverState === "open") {
            return { text: "PLAYING · " + venue +
                     " · press MUTE at the top to silence", cls: "c-safe" };
        }
        if (serverState === "closed") {
            var reason = watchdogMissing ?
                "safety mute, missing: " + watchdogMissing.join(", ") : closeReason;
            return { text: "MUTED" + (reason ? " (" + reason + ")" : "") +
                     " · " + venue + " · use the button at the top to apply " +
                     "the venue levels", cls: "" };
        }
        return { text: "UNKNOWN · outputs may be live · press MUTE at the top",
                 cls: "c-danger" };
    }

    function updateGateUI() {
        var line = outputLine();
        var el = document.getElementById("cfg-output-line");
        if (el) {
            el.textContent = line.text;
            el.className = "oc-output-line" + (line.cls ? " " + line.cls : "");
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
                updateGateUI();

                // Pre-select current venue in dropdown
                var sel = document.getElementById("venue-select");
                if (sel && currentVenue) {
                    sel.value = currentVenue;
                }
            })
            .catch(function (err) {
                setStatus("venue-status", "Failed to get the venue: " + err.message, "c-danger");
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

    // UX (WS-A, owner-found): the applied gains changed on the server; the
    // Config tab re-reads them (never a stale "-inf").
    function gainsChanged() {
        document.dispatchEvent(new CustomEvent("pi-audio-gains-changed"));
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
            if (!data) return;
            var gate = data.gate;
            var alerts = data.safety_alerts;
            var before = JSON.stringify([serverState, muting, currentVenue,
                                         closeReason, watchdogMissing]);
            if (gate) {
                // The gate STATE on every /ws/system message, as the banner and
                // the MUTE button use it: a change made anywhere (the API,
                // another tab, MUTE, GM's watchdog / gain-integrity close)
                // reaches this tab too.
                serverState = gate.state === "open" || gate.state === "closed" ?
                    gate.state : "unknown";
                muting = gate.mute_in_progress === true;
                if (gate.venue) currentVenue = gate.venue;
                // F-320 E c2 (AE): why GM closed the gate on its own; shown
                // until the next open.
                closeReason = gate.close_reason || null;
            }
            if (alerts) {
                watchdogMissing = alerts.watchdog_latched === true ?
                    (alerts.watchdog_missing_nodes || []) : null;
            }
            var after = JSON.stringify([serverState, muting, currentVenue,
                                        closeReason, watchdogMissing]);
            if (after !== before) updateGateUI();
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
