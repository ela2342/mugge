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
 * buttons) the banner says MUTE FAILED until a MUTE or Close Gate
 * succeeds; opening the gate never clears it (UX fff8391d, AE M4).  Any
 * other state it cannot confirm reads AUDIO STATE UNKNOWN.
 *
 * While a mute sweep runs (``gate.mute_in_progress``) the banner reads
 * MUTING (UX 428b03d6 W7), ahead of every other text.  When the sweep
 * ends the server's latch decides: MUTE FAILED or the closed text.  A
 * client-side failure (e.g. its 10 s timeout) during that sweep is then
 * superseded by the server's outcome, since the sweep it joined is done.
 *
 * F-609 (UX r1 0fa7ae34): a confirmed closed gate reads "MUTED". F-320 E
 * c2 (UX partC r2 (b)): when GM finds a gain above 0 while muted and sets
 * it back to 0, a notice under the banner says so until it is clicked.
 * It keys on GM's machine-readable fields (Arch OK), never on the
 * close_reason text: ``gate.close_reason_code`` "rezero",
 * ``close_reason_channels`` and ``close_reason_at_ms``. A new re-zero (a
 * new at_ms) shows it again; opening the gate does not hide it.
 */

"use strict";

(function () {

    var TEXT_CLOSED = "MUTED — no audio output";
    var TEXT_MUTE_FAILED = "MUTE FAILED: outputs may still be live. " +
        "Press MUTE again. If it fails again, turn the amps and " +
        "IEM/headphone feeds off.";
    var TEXT_UNKNOWN = "AUDIO STATE UNKNOWN: outputs may be live. " +
        "Press MUTE. If that fails, turn the amps and IEM/headphone feeds off.";
    var TEXT_MUTING = "MUTING: setting all outputs to zero (normally a few " +
        "seconds). Outputs may still be live. If you still hear the PA, " +
        "monitors or in-ears, turn the amps and IEM/headphone feeds down " +
        "or off now.";

    var banner = null;
    var gateState = "unknown";   // "open" | "closed" | "unknown"
    var serverLatched = false;   // gate.mute_unverified from /ws/system
    var clientMuteFailed = false; // last MUTE / Close Gate here failed
    var inProgress = false;      // gate.mute_in_progress from /ws/system

    // -- F-320 E c2 re-zero notice --

    var REZERO_KEY = "pi-audio-rezero-dismissed";
    var notice = null;

    function dismissedAt() {
        try { return window.sessionStorage.getItem(REZERO_KEY); }
        catch (e) { return null; }
    }

    function rezeroText(channels) {
        return "A gain was found above 0 while muted and was set back to 0 (" +
            (channels && channels.length ? channels.join(", ") : "an output") +
            "). Click to dismiss.";
    }

    function updateRezero(gate) {
        if (gate.close_reason_code !== "rezero" || !gate.close_reason_at_ms) return;
        var at = String(gate.close_reason_at_ms);
        if (at === dismissedAt()) return;
        if (!notice) {
            notice = document.createElement("div");
            notice.className = "oc-rezero-notice";
            notice.setAttribute("role", "alert");
            notice.setAttribute("data-testid", "rezero-notice");
            notice.addEventListener("click", function () {
                try { window.sessionStorage.setItem(REZERO_KEY, notice.dataset.at); }
                catch (e) { /* no storage: dismiss for this page only */ }
                notice.dataset.dismissed = notice.dataset.at;
                notice.style.display = "none";
            });
            document.body.appendChild(notice);
        }
        if (notice.dataset.dismissed === at) return;
        notice.dataset.at = at;
        notice.textContent = rezeroText(gate.close_reason_channels);
        notice.style.display = "";
    }

    function updateBanner() {
        if (!banner) banner = document.getElementById("gate-banner");
        if (!banner) return;
        var failed = serverLatched || clientMuteFailed;
        var hidden = gateState === "open" && !failed && !inProgress;
        var text = inProgress ? TEXT_MUTING :
            failed ? TEXT_MUTE_FAILED :
            gateState === "closed" ? TEXT_CLOSED : TEXT_UNKNOWN;
        var textEl = banner.querySelector(".gate-banner-text");
        if (textEl) textEl.textContent = text;
        banner.setAttribute("data-banner-state",
            inProgress ? "muting" : failed ? "mute_failed" : gateState);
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
            var nowInProgress = gate.mute_in_progress === true;
            // The sweep ended: its outcome is the server latch (W7). A lost
            // /ws/system (F-608, ``stale``) is no outcome: a failed MUTE here
            // stays MUTE FAILED.
            if (inProgress && !nowInProgress && !data.stale) clientMuteFailed = false;
            inProgress = nowInProgress;
            updateBanner();
            if (!data.stale) updateRezero(gate);
        }
    });

})();
