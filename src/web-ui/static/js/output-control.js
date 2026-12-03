/**
 * F-609 (D-112, D-118) - one output control: MUTE and the gate are one.
 *
 * UX r1 0fa7ae34 (AE released). The status-bar button is the only control:
 *
 *   state                      label                          one press
 *   playing (gate open)        red "MUTE"                     mutes, no confirm
 *   muted, confirmed           grey "MUTED · Apply venue      opens the confirm
 *                              levels…"
 *   mute running               red "MUTING…"                  nothing new
 *   mute failed / unknown      red "MUTE"                     mutes again
 *
 * The way back is not an unmute (F-439): it applies the loaded venue's
 * levels, with no fade (F-315), after the limiter check. It is always a
 * press plus a confirm, so a stray press never makes sound.
 *
 * Underneath nothing changes: the same /api/v1/audio/mute and
 * /api/v1/venue/gate/open endpoints, guards and refusals.
 *
 * Exposes PiAudio.OutputControl:
 *   buttonState()  -> { label, kind, title, lines? }   kind: "mute" | "muted" | "muting";
 *                     lines: the two display lines for "muted" (label = their
 *                     text joined by " · ")
 *   press()        -> the one-press action for the current state
 *   mute()         -> Promise<boolean>, the MUTE request (10 s timeout)
 *   openApplyDialog()
 * and dispatches "pi-audio-output-state" whenever the button state changes.
 * Loads after app.js (PiAudio) and before statusbar.js uses it.
 */

"use strict";

(function () {

    // No answer to MUTE within this time counts as a failed mute (F-439 W1).
    var MUTE_TIMEOUT_MS = 10000;

    var LABEL_MUTE = "MUTE";
    var LABEL_MUTED = "MUTED · Apply venue levels…";
    var LABEL_MUTING = "MUTING…";

    var TITLE_MUTE = "Mute all outputs now";
    var TITLE_MUTED = "All outputs are muted. Press to apply the venue " +
        "levels (asks first).";
    var TITLE_MUTING = "A mute is running; it continues.";
    var TITLE_UNKNOWN = "Output state not confirmed: press to mute.";

    // UX r1 section 2: refusals shown in place of the Apply button.
    var REFUSAL = {
        mute_in_progress: "Not applied: a mute is still running. Wait until " +
            "it finishes, then try again.",
        mute_unverified: "Not applied: the last mute could not be " +
            "confirmed, so outputs may still be live. Press MUTE until it " +
            "succeeds, then apply the levels. If MUTE keeps failing, turn " +
            "the amps and IEM/headphone feeds off.",
        // F-320 E (UX r1 74edd8a7): GM is confirming every gain at 0.
        gate_state_unknown: "Not applied: the system is still checking that " +
            "every output is at 0 (normally a few seconds after a start). " +
            "Try again in a moment.",
        no_venue: "No venue loaded: load a venue first."
    };

    function watchdogRefusal(missing) {
        return "Not applied: the safety mute is active (missing: " +
            (missing && missing.length ? missing.join(", ") : "an audio node") +
            "). It lifts when the device is back.";
    }

    // What /ws/system says. null = no reading yet (shown as unknown).
    var sys = {
        state: null,            // "open" | "closed" | "unknown"
        muting: false,          // gate.mute_in_progress
        unverified: false,      // gate.mute_unverified
        venue: null,            // gate.venue
        watchdogLatched: false, // alerts.watchdog_latched
        watchdogMissing: []     // alerts.watchdog_missing_nodes
    };
    // A failed MUTE here: the button stays MUTE until a reading says closed.
    var localFailed = false;
    // After this tab's own Apply, a /ws/system reading taken just before GM
    // opened the gate (GM is polled ~0.5 s) must not show MUTED while the
    // outputs play: for this long a "closed" reading still shows MUTE (the
    // safe direction: a press then mutes). A later frame corrects it.
    var OWN_APPLY_HOLD_MS = 1500;
    var holdOpenUntil = 0;
    // The last open/closed state the server reported (not this tab's own
    // optimistic one), for the gain re-read on a confirmed change.
    var lastServed = null;
    // The last /ws/system gate section seen (diagnostics only).
    var lastFrame = null;
    var lastKind = null;
    var dialog = null;

    function buttonState() {
        if (sys.muting) {
            return { label: LABEL_MUTING, kind: "muting", title: TITLE_MUTING };
        }
        if (sys.state === "closed" && !sys.unverified && !localFailed) {
            // UX (a81e3040 review): two lines; line 1 at the button's
            // normal size, only line 2 small (the label stays one string).
            return { label: LABEL_MUTED, kind: "muted", title: TITLE_MUTED,
                     lines: ["MUTED", "Apply venue levels…"] };
        }
        return { label: LABEL_MUTE, kind: "mute",
                 title: sys.state === "open" ? TITLE_MUTE : TITLE_UNKNOWN };
    }

    function notify() {
        var st = buttonState();
        if (st.kind !== lastKind || st.label !== (notify.lastLabel || "")) {
            lastKind = st.kind;
            notify.lastLabel = st.label;
            document.dispatchEvent(new CustomEvent("pi-audio-output-state",
                { detail: st }));
        }
        if (dialog) refreshDialogGuard();
    }

    function reportMute(ok) {
        // gate-banner.js shows MUTE FAILED until a mute succeeds (F-439 W1/W2)
        document.dispatchEvent(new CustomEvent("pi-audio-mute",
            { detail: { ok: ok } }));
    }

    function gainsChanged() {
        document.dispatchEvent(new CustomEvent("pi-audio-gains-changed"));
    }

    // -- MUTE (always acts, whatever the screen shows; AE) --

    function mute() {
        holdOpenUntil = 0;
        var ctl = new AbortController();
        var timer = setTimeout(function () { ctl.abort(); }, MUTE_TIMEOUT_MS);
        return fetch("/api/v1/audio/mute", { method: "POST", signal: ctl.signal })
            .then(function (res) {
                clearTimeout(timer);
                var ok = res.ok;
                localFailed = !ok;
                if (ok) sys.state = "closed";
                reportMute(ok);
                notify();
                if (ok) gainsChanged();
                return ok;
            })
            .catch(function () {
                clearTimeout(timer);
                localFailed = true;
                reportMute(false);
                notify();
                return false;
            });
    }

    function press() {
        var kind = buttonState().kind;
        if (kind === "muting") return Promise.resolve(null);
        if (kind === "muted") { openApplyDialog(); return Promise.resolve(null); }
        return mute();
    }

    // -- The confirm (today's Open Gate confirm, moved here) --

    function el(tag, cls, text) {
        var e = document.createElement(tag);
        if (cls) e.className = cls;
        if (text !== undefined) e.textContent = text;
        return e;
    }

    function dbText(ch) {
        if (!(ch.gain_mult > 0)) return null;   // 0 / -inf: muted by the venue
        return Number(ch.gain_db).toFixed(1) + " dB";
    }

    var CH_LABEL = {
        "1_sat_l": "Left", "2_sat_r": "Right", "3_sub1_lp": "Sub 1",
        "4_sub2_lp": "Sub 2", "5_eng_l": "HP L", "6_eng_r": "HP R",
        "7_iem_l": "IEM L", "8_iem_r": "IEM R"
    };

    function levelsText(channels) {
        var on = [], off = [];
        for (var i = 0; i < channels.length; i++) {
            var ch = channels[i];
            var name = CH_LABEL[ch.key] || ch.key;
            var db = dbText(ch);
            if (db) on.push(name + " " + db); else off.push(name);
        }
        return {
            on: on.join(" · "),
            off: off.length ? off.join(", ") + " muted (venue)" : ""
        };
    }

    function closeDialog() {
        if (!dialog) return;
        document.removeEventListener("keydown", dialog.onKey, true);
        if (dialog.root.parentNode) dialog.root.parentNode.removeChild(dialog.root);
        dialog = null;
    }

    // The Apply button is disabled while a mute runs or the state is not a
    // confirmed mute; the reason shows in its place.
    function guardReason() {
        if (sys.muting) return REFUSAL.mute_in_progress;
        if (sys.unverified || localFailed) return REFUSAL.mute_unverified;
        if (sys.watchdogLatched) return watchdogRefusal(sys.watchdogMissing);
        if (sys.state !== "closed") return REFUSAL.gate_state_unknown;
        return null;
    }

    function showRefusal(text) {
        if (!dialog) return;
        dialog.refusal.textContent = text;
        dialog.refusal.style.display = text ? "" : "none";
        dialog.apply.style.display = text ? "none" : "";
    }

    function refreshDialogGuard() {
        if (!dialog || dialog.busy || dialog.serverRefused) return;
        if (!dialog.venue) { showRefusal(REFUSAL.no_venue); return; }
        if (!dialog.loaded) return;
        showRefusal(guardReason());
    }

    function buildDialog() {
        var root = el("div", "oc-backdrop");
        root.setAttribute("data-testid", "apply-levels-dialog");
        var box = el("div", "oc-dialog");
        box.setAttribute("role", "dialog");
        box.setAttribute("aria-modal", "true");
        box.setAttribute("aria-labelledby", "oc-dialog-title");
        var title = el("div", "oc-title", "Apply venue levels?");
        title.id = "oc-dialog-title";
        var venue = el("div", "oc-venue", "Venue: …");
        var lead = el("div", "oc-text",
            "Outputs step straight to the venue gains, no fade-in:");
        var on = el("div", "oc-levels", "Reading the venue levels…");
        var off = el("div", "oc-levels oc-off", "");
        var warn = el("div", "oc-text",
            "This raises the levels. Hand-made gain changes are not restored.");
        var refusal = el("div", "oc-refusal c-danger", "");
        refusal.setAttribute("data-testid", "apply-levels-refusal");
        refusal.style.display = "none";
        var actions = el("div", "oc-actions");
        var cancel = el("button", "cfg-reset-btn oc-cancel", "Cancel");
        cancel.type = "button";
        var apply = el("button", "cfg-apply-btn oc-apply", "Apply levels");
        apply.type = "button";
        apply.disabled = true;
        apply.setAttribute("data-testid", "apply-levels-confirm");
        actions.appendChild(cancel);
        actions.appendChild(refusal);
        actions.appendChild(apply);
        [title, venue, lead, on, off, warn, actions].forEach(function (c) {
            box.appendChild(c);
        });
        root.appendChild(box);
        root.addEventListener("click", function (e) {
            if (e.target === root) closeDialog();
        });
        cancel.addEventListener("click", closeDialog);
        apply.addEventListener("click", applyLevels);
        return { root: root, venueEl: venue, on: on, off: off, refusal: refusal,
                 apply: apply, cancel: cancel, venue: null, loaded: false,
                 busy: false, serverRefused: false };
    }

    function openApplyDialog() {
        if (dialog) return;
        dialog = buildDialog();
        var d = dialog;
        d.onKey = function (e) { if (e.key === "Escape") closeDialog(); };
        document.addEventListener("keydown", d.onKey, true);
        document.body.appendChild(d.root);
        d.cancel.focus();

        // The levels are read from the active venue AT the press (UX r1).
        fetch("/api/v1/venue/current")
            .then(function (r) {
                if (!r.ok) throw new Error("HTTP " + r.status);
                return r.json();
            })
            .then(function (cur) {
                if (dialog !== d) return null;
                d.venue = cur.venue || null;
                if (!d.venue) {
                    d.venueEl.textContent = "Venue: none";
                    d.on.textContent = "";
                    showRefusal(REFUSAL.no_venue);
                    return null;
                }
                d.venueEl.textContent = "Venue: " + d.venue;
                return fetch("/api/v1/venue/detail?name=" +
                             encodeURIComponent(d.venue))
                    .then(function (r) {
                        if (!r.ok) throw new Error("HTTP " + r.status);
                        return r.json();
                    });
            })
            .then(function (detail) {
                if (!detail || dialog !== d) return;
                var t = levelsText(detail.channels || []);
                d.on.textContent = t.on || "All outputs muted (venue)";
                d.off.textContent = t.off;
                d.loaded = true;
                d.apply.disabled = false;
                refreshDialogGuard();
            })
            .catch(function (err) {
                if (dialog !== d) return;
                d.on.textContent = "";
                showRefusal("Not applied: the venue levels could not be read (" +
                            err.message + ").");
            });
    }

    function applyLevels() {
        var d = dialog;
        if (!d || d.busy || !d.loaded) return;
        var guard = guardReason();
        if (guard) { showRefusal(guard); return; }
        d.busy = true;
        d.apply.disabled = true;
        d.apply.textContent = "Applying…";
        fetch("/api/v1/venue/gate/open", {
            method: "POST",
            headers: { "Content-Type": "application/json" },
            body: "{}"
        })
            .then(function (r) { return r.json(); })
            .then(function (data) {
                if (dialog !== d) return;
                d.busy = false;
                if (data && data.ok) {
                    sys.state = "open";
                    holdOpenUntil = Date.now() + OWN_APPLY_HOLD_MS;
                    localFailed = false;
                    notify();
                    gainsChanged();
                    closeDialog();
                    return;
                }
                d.serverRefused = true;
                showRefusal(refusalText(data));
            })
            .catch(function (err) {
                if (dialog !== d) return;
                d.busy = false;
                d.serverRefused = true;
                showRefusal("Not applied: request failed (" + err.message + ").");
            });
    }

    // Keyed on the server's exact codes (F-439 W8), never on its text; the
    // limiter guard's words come from the server (UX r2 b8717e63).
    function refusalText(data) {
        var code = data && data.error;
        if (REFUSAL[code]) return REFUSAL[code];
        if (code === "limiter_missing" || code === "limiter_mismatch") {
            return data.detail;  // already "Not applied: ..." (limiter_indicators)
        }
        // The watchdog and "no venue" cases are caught before the request
        // (guardReason, the venue read); a late one shows GM's own words.
        var detail = (data && (data.detail || data.error)) || "unknown error";
        return "Not applied: " + detail;
    }

    // -- /ws/system --

    PiAudio.registerGlobalConsumer("output-control", {
        init: function () {
            fetch("/api/v1/audio/mute-status")
                .then(function (r) { return r.ok ? r.json() : null; })
                .then(function (data) {
                    if (sys.state === null && data &&
                        (data.gate === "open" || data.gate === "closed")) {
                        sys.state = data.gate;
                    }
                    notify();
                })
                .catch(function () { notify(); });
        },
        onSystem: function (data) {
            if (!data) return;
            var gate = data.gate;
            lastFrame = { gate: gate || null, stale: !!data.stale,
                          safety_alerts: data.safety_alerts || null };
            if (gate) {
                var st = gate.state === "open" || gate.state === "closed" ?
                    gate.state : "unknown";
                // A lost /ws/system (F-608) is no reading: keep a failed MUTE.
                if (!data.stale && st === "closed" && gate.mute_unverified !== true) {
                    localFailed = false;
                }
                if (st === "closed" && Date.now() < holdOpenUntil) st = "open";
                // The server confirmed a new open/closed state: re-read the
                // applied gains. The read right after this tab's Apply can
                // land mid-ramp (GM's 30-step open ramp; CI 46395192296 saw
                // -27 dB for a -20 dB venue), so the Config tab never keeps a
                // stale value.
                var served = gate.state === "open" || gate.state === "closed" ?
                    gate.state : null;
                var confirmedChange = !data.stale && served !== null
                    && lastServed !== null && served !== lastServed;
                if (!data.stale && served !== null) lastServed = served;
                sys.state = st;
                if (confirmedChange) gainsChanged();
                sys.muting = gate.mute_in_progress === true;
                sys.unverified = gate.mute_unverified === true;
                sys.venue = gate.venue || null;
            }
            var alerts = data.safety_alerts;
            if (alerts) {
                sys.watchdogLatched = alerts.watchdog_latched === true;
                sys.watchdogMissing = alerts.watchdog_missing_nodes || [];
            }
            notify();
        }
    });

    PiAudio.OutputControl = {
        buttonState: buttonState,
        press: press,
        mute: mute,
        openApplyDialog: openApplyDialog,
        closeApplyDialog: closeDialog,
        // Diagnostics (tests): what this control last saw and decided.
        debugState: function () {
            return { sys: sys, localFailed: localFailed,
                     holdOpenUntil: holdOpenUntil, lastServed: lastServed,
                     lastFrame: lastFrame, button: buttonState() };
        }
    };

})();
