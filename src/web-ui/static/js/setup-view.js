/**
 * US-184 "What the setup does" (UX design r1 89151e3f, AE facts 7d0251e2).
 *
 * A standalone renderer for GET /api/v1/setup-view: one graph, a line per
 * output channel (the running filter + the channel gain, before the limiter),
 * the per-speaker limit as a dashed line, a legend that can hide/show a
 * channel, and the gate / unreadable / stale states (UX sections 1-3, 5).
 * A preview (UX section 4) draws a second view dashed ("after the change").
 *
 * No mount point in the page yet (phase 2). Use:
 *   SetupView.mount(element)            fetch + render, with a [re-read] button
 *   SetupView.render(element, view, opts)   opts.after = a second view (preview)
 *   SetupView.refresh(element)          re-read (after a venue load, gate change,
 *                                       deploy or activate)
 * Read-only: it only GETs.
 */

"use strict";

(function (root) {

    var API = "/api/v1/setup-view";
    var SVGNS = "http://www.w3.org/2000/svg";
    var W = 760, H = 300, PAD = { l: 52, r: 12, t: 10, b: 30 };
    var COLORS = {
        left: "#4fa3ff", right: "#ff8c42", sub1: "#5cd65c", sub2: "#c77dff",
        hp_l: "#ffd23f", hp_r: "#ffb3c1", iem_l: "#3fd0d4", iem_r: "#b0b0b0"
    };
    var XTICKS = [20, 50, 100, 200, 500, 1000, 2000, 5000, 10000, 20000];
    var TEXT = {
        title: "What the setup does",
        closed: "MUTED: nothing reaches the speakers now. The lines show " +
            "what you get after applying the venue levels.",
        unknown: "Output state unknown: outputs may be live",
        yLabel: "output level before the limiter (dBFS)",
        subNote: "same signal on L and R (bass is usually mono)",
        limiterNote: "Where the curve is above the dashed line, a full-scale sine " +
            "at that frequency is held down to the line. Music has many frequencies " +
            "at once; the limiter acts on the total peak, so it can also act where " +
            "the curve is below the line.",
        empty: "Can't read the running setup",
        reread: "⟳"
    };

    function el(tag, attrs, text) {
        var n = document.createElement(tag);
        for (var k in attrs || {}) n.setAttribute(k, attrs[k]);
        if (text != null) n.textContent = text;
        return n;
    }

    function svgEl(tag, attrs) {
        var n = document.createElementNS(SVGNS, tag);
        for (var k in attrs || {}) n.setAttribute(k, attrs[k]);
        return n;
    }

    function fmt(v, digits) { return v == null ? "?" : Number(v).toFixed(digits); }

    function legendText(c, after) {
        if (c.state === "muted") return c.reason + " · no line";
        if (c.state === "unreadable") return c.reason;
        var gain = "gain " + fmt(c.gain_db, 1) + " dB";
        if (after && after.gain_db != null && after.gain_db !== c.gain_db) {
            gain = "gain " + fmt(c.gain_db, 1) + " → " + fmt(after.gain_db, 1) + " dB";
        }
        var parts = [gain, "delay " + (c.delay_ms == null ? "?" : fmt(c.delay_ms, 2)) + " ms"];
        if (c.limit_dbfs != null) parts.push("limit " + fmt(c.limit_dbfs, 1) + " dBFS");
        return parts.join(" · ");
    }

    // Y range: the drawn lines and limits, rounded out to 10 dB steps (UX 5).
    function yRange(views) {
        var lo = Infinity, hi = -Infinity;
        views.forEach(function (v) {
            (v ? v.channels : []).forEach(function (c) {
                (c.db || []).forEach(function (d) { lo = Math.min(lo, d); hi = Math.max(hi, d); });
                if (c.db && c.limit_dbfs != null) {
                    lo = Math.min(lo, c.limit_dbfs); hi = Math.max(hi, c.limit_dbfs);
                }
            });
        });
        if (!isFinite(lo)) return [-80, 0];
        lo = Math.floor((lo - 5) / 10) * 10;
        hi = Math.ceil((hi + 5) / 10) * 10;
        return [Math.max(lo, hi - 120), hi];
    }

    function makeScales(range) {
        var x0 = Math.log(20), x1 = Math.log(20000);
        return {
            x: function (f) { return PAD.l + (Math.log(f) - x0) / (x1 - x0) * (W - PAD.l - PAD.r); },
            y: function (d) { return PAD.t + (range[1] - d) / (range[1] - range[0]) * (H - PAD.t - PAD.b); }
        };
    }

    function pathFor(freqs, db, s) {
        var p = "";
        for (var i = 0; i < freqs.length; i++) {
            p += (i ? "L" : "M") + s.x(freqs[i]).toFixed(1) + "," + s.y(db[i]).toFixed(1);
        }
        return p;
    }

    function drawGraph(view, after, hidden) {
        var range = yRange([view, after]);
        var s = makeScales(range);
        var svg = svgEl("svg", { viewBox: "0 0 " + W + " " + H, width: "100%",
            preserveAspectRatio: "none", role: "img", "aria-label": TEXT.title,
            "class": "setup-view-graph", style: "max-height:300px;display:block" });
        var axis = svgEl("g", { stroke: "#555", "stroke-width": "1", fill: "#999",
            "font-size": "11" });
        for (var d = range[0]; d <= range[1]; d += 10) {
            var y = s.y(d);
            axis.appendChild(svgEl("line", { x1: PAD.l, x2: W - PAD.r, y1: y, y2: y,
                "stroke-dasharray": d === 0 ? "4,3" : "1,3" }));
            var t = svgEl("text", { x: PAD.l - 6, y: y + 4, "text-anchor": "end", stroke: "none" });
            t.textContent = String(d);
            axis.appendChild(t);
        }
        XTICKS.forEach(function (f) {
            var x = s.x(f);
            axis.appendChild(svgEl("line", { x1: x, x2: x, y1: PAD.t, y2: H - PAD.b, "stroke-dasharray": "1,3" }));
            var t = svgEl("text", { x: x, y: H - PAD.b + 16, "text-anchor": "middle", stroke: "none" });
            t.textContent = f >= 1000 ? (f / 1000) + "k" : String(f);
            axis.appendChild(t);
        });
        var yl = svgEl("text", { x: 12, y: H / 2, transform: "rotate(-90 12 " + (H / 2) + ")",
            "text-anchor": "middle", stroke: "none", "class": "setup-view-ylabel" });
        yl.textContent = TEXT.yLabel;
        axis.appendChild(yl);
        svg.appendChild(axis);

        var faded = view.gate === "closed";
        function drawSet(v, dashedSet, tag) {
            v.channels.forEach(function (c) {
                if (!c.db || hidden[c.key]) return;
                var color = COLORS[c.key] || "#ccc";
                var dash = dashedSet || faded ? "6,4" : "";
                svg.appendChild(svgEl("path", { d: pathFor(v.freqs_hz, c.db, s), fill: "none",
                    stroke: color, "stroke-width": "2", "stroke-dasharray": dash,
                    opacity: faded && !dashedSet ? "0.55" : "1",
                    "data-channel": c.key, "data-set": tag }));
                if (c.limit_dbfs != null && tag === "now") {
                    var y = s.y(c.limit_dbfs);
                    svg.appendChild(svgEl("line", { x1: PAD.l, x2: W - PAD.r, y1: y, y2: y,
                        stroke: color, "stroke-width": "1", "stroke-dasharray": "2,4",
                        "data-limit": c.key }));
                    var lt = svgEl("text", { x: W - PAD.r - 4, y: y - 3, fill: color,
                        "font-size": "10", "text-anchor": "end" });
                    lt.textContent = c.label + " limit " + fmt(c.limit_dbfs, 1);
                    svg.appendChild(lt);
                }
            });
        }
        drawSet(view, false, "now");
        if (after) drawSet(after, true, "after");
        return svg;
    }

    function render(container, view, opts) {
        opts = opts || {};
        var after = opts.after || null;
        var hidden = container._setupHidden || (container._setupHidden = {});
        container.innerHTML = "";
        var box = el("section", { "class": "setup-view", "data-gate": view.gate,
            "data-state": view.message ? "empty" : "drawn" });
        box.appendChild(el("h3", {}, TEXT.title));

        var head = el("div", { "class": "setup-view-head" });
        var f = view.filters || {};
        head.appendChild(document.createTextNode("Showing: filters " +
            (f.loaded ? f.loaded + " (running)" : "?") + " · venue " + (view.venue || "?") +
            " · gate " + String(view.gate).toUpperCase() + " · " + view.read_at + " "));
        var btn = el("button", { type: "button", "class": "setup-view-reread",
            title: "Read again", "aria-label": "Read again" }, TEXT.reread);
        btn.addEventListener("click", function () { refresh(container); });
        head.appendChild(btn);
        box.appendChild(head);
        if (f.restart_needed && f.current) {
            box.appendChild(el("div", { "class": "setup-view-restart" },
                f.current + " runs after the next audio engine restart"));
        }
        if (view.gate === "closed") {
            box.appendChild(el("div", { "class": "setup-view-banner", "data-banner": "closed",
                style: "background:#7a5b00;color:#fff;padding:4px 8px" }, TEXT.closed));
        } else if (view.gate !== "open") {
            box.appendChild(el("div", { "class": "setup-view-banner", "data-banner": "unknown",
                style: "background:#8b1a1a;color:#fff;padding:4px 8px" }, TEXT.unknown));
        }
        if (view.message) {
            box.appendChild(el("div", { "class": "setup-view-empty" }, view.message));
        } else {
            box.appendChild(drawGraph(view, after, hidden));
            box.appendChild(el("div", { "class": "setup-view-note",
                style: "font-size:0.85em;opacity:0.8" }, TEXT.limiterNote));
        }

        var afterBy = {};
        (after ? after.channels : []).forEach(function (c) { afterBy[c.key] = c; });
        var legend = el("ul", { "class": "setup-view-legend", style: "list-style:none;padding:0" });
        view.channels.forEach(function (c) {
            var li = el("li", { "data-channel": c.key, "data-state": c.state,
                style: "cursor:pointer;opacity:" + (hidden[c.key] ? "0.4" : "1") });
            li.appendChild(el("span", { "class": "setup-view-swatch",
                style: "display:inline-block;width:10px;height:10px;margin-right:6px;background:" +
                    (COLORS[c.key] || "#ccc") }));
            li.appendChild(el("span", { "class": "setup-view-label",
                style: "display:inline-block;min-width:4.5em" }, c.label));
            li.appendChild(el("span", { "class": "setup-view-values" }, legendText(c, afterBy[c.key])));
            if (c.sum_lr && c.state === "ok") {
                li.appendChild(el("div", { "class": "setup-view-subnote",
                    style: "margin-left:16px;font-size:0.85em;opacity:0.8" }, "(" + TEXT.subNote + ")"));
            }
            li.addEventListener("click", function () {
                hidden[c.key] = !hidden[c.key];
                render(container, view, opts);
            });
            legend.appendChild(li);
        });
        box.appendChild(legend);
        container.appendChild(box);
        container._setupView = view;
        container._setupOpts = opts;
        return box;
    }

    function refresh(container) {
        return fetch(API)
            .then(function (r) { if (!r.ok) throw new Error("HTTP " + r.status); return r.json(); })
            .then(function (view) { return render(container, view, container._setupOpts || {}); })
            .catch(function () {
                container.innerHTML = "";
                container.appendChild(el("section", { "class": "setup-view", "data-state": "error" }));
                container.firstChild.appendChild(el("h3", {}, TEXT.title));
                container.firstChild.appendChild(el("div", { "class": "setup-view-empty" }, TEXT.empty));
            });
    }

    function mount(container, opts) {
        container._setupOpts = opts || {};
        return refresh(container);
    }

    root.SetupView = { mount: mount, render: render, refresh: refresh, TEXT: TEXT, COLORS: COLORS };

})(typeof window !== "undefined" ? window : this);
