/**
 * US-126 — Persistent audio gate banner.
 *
 * Shows a full-width red banner on ALL tabs unless the D-063 audio gate
 * is confirmed open.  Listens to /ws/system for gate state at ~1 Hz.  On
 * init, fetches /api/v1/audio/mute-status for immediate state before the
 * first WebSocket frame arrives.
 *
 * F-439 (UX 16265b4e W1/W2): "No audio output" only for a confirmed
 * closed gate.  After a failed mute (server latch ``gate.mute_unverified``,
 * or a "pi-audio-mute" event with ok false from the MUTE / Close Gate
 * buttons) the banner says MUTE FAILED until a mute succeeds or the gate
 * reads open.  Any other state it cannot confirm reads AUDIO STATE UNKNOWN.
 */

"use strict";

(function () {

    var TEXT_CLOSED = "AUDIO GATE CLOSED — No audio output";
    var TEXT_MUTE_FAILED = "MUTE FAILED: outputs may still be live. " +
        "Press MUTE again. If it fails again, turn the amps off.";
    var TEXT_UNKNOWN = "AUDIO STATE UNKNOWN: outputs may be live. " +
        "Press MUTE. If that fails, turn the amps off.";

    var banner = null;
    var gateState = "unknown";   // "open" | "closed" | "unknown"
    var serverLatched = false;   // gate.mute_unverified from /ws/system
    var clientMuteFailed = false; // last MUTE / Close Gate here failed

    function updateBanner() {
        if (!banner) banner = document.getElementById("gate-banner");
        if (!banner) return;
        var failed = serverLatched || clientMuteFailed;
        var hidden = gateState === "open" && !failed;
        var text = failed ? TEXT_MUTE_FAILED :
            gateState === "closed" ? TEXT_CLOSED : TEXT_UNKNOWN;
        var textEl = banner.querySelector(".gate-banner-text");
        if (textEl) textEl.textContent = text;
        banner.setAttribute("data-banner-state",
            failed ? "mute_failed" : gateState);
        banner.style.display = hidden ? "none" : "flex";
        document.body.classList.toggle("gate-banner-visible", !hidden);
    }

    document.addEventListener("pi-audio-mute", function (ev) {
        clientMuteFailed = !(ev.detail && ev.detail.ok === true);
        updateBanner();
    });

    PiAudio.registerGlobalConsumer("gate-banner", {
        init: function () {
            fetch("/api/v1/audio/mute-status")
                .then(function (r) { return r.ok ? r.json() : null; })
                .then(function (data) {
                    // Only a fresh reading sets the state; else unknown.
                    if (data && (data.gate === "open" || data.gate === "closed")) {
                        gateState = data.gate;
                    }
                    updateBanner();
                })
                .catch(function () {
                    // Server unreachable: unknown, never "No audio output"
                    updateBanner();
                });
        },
        onSystem: function (data) {
            var gate = data && data.gate;
            if (!gate) return;
            gateState = gate.state === "open" || gate.state === "closed" ?
                gate.state : "unknown";
            serverLatched = gate.mute_unverified === true;
            if (gateState === "open" && !serverLatched) clientMuteFailed = false;
            updateBanner();
        }
    });

})();
