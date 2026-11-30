/**
 * D-020 Web UI -- Speaker configuration module (US-089).
 *
 * Provides list/detail/create/edit/delete for speaker identities and
 * profiles via the REST API at /api/v1/speakers/*.
 *
 * Profile create/edit form is topology-aware (T-089-6): selecting a
 * topology auto-generates the correct number of speaker rows with
 * sensible defaults for roles, filter types, and channel assignments.
 * A live channel budget counter tracks USBStreamer channel usage.
 *
 * Integrates into the Config tab below gain/quantum controls. Data is
 * fetched on view show.
 */

"use strict";

(function () {

    var API = "/api/v1/speakers";
    var MAX_CHANNELS = 8; // USBStreamer 8-ch limit

    // F-439 W4 (UX 695b493d): activation stopped because the mute failed.
    var MUTE_FAILED_TEXT = "Not activated: outputs could not be confirmed " +
        "muted, so the profile was NOT applied. The previous profile is still " +
        "active. Some outputs may already be silent, others may still be " +
        "live. Press MUTE, then try again. If MUTE fails, turn the amps and " +
        "IEM/headphone feeds off.";

    // D-123 (owner): speakers without power data are silent until the owner
    // sets their limiter or enters power data. Texts: UX r4 ad396409 with
    // team-lead's changes and the silent addendum ade8f7c7; the warning and
    // "set by you" texts come from the server (app/limiter_notices.py).
    var NODATA_IDENTITY_TEXT = "No power data for {speaker}: this speaker stays " +
        "silent until you set its limiter or enter its power data.";
    var LIMIT_ALT_TEXT = "Or enter its power (W, continuous) and impedance (\u03a9) " +
        "from the data sheet below; the limiter is then computed for you.";
    var LIMIT_CAPPED_TEXT = "Set to the amp limit, {cap} dBFS.";
    var LIMIT_SAVED_TEXT = "Saved. The new limit takes effect after the next " +
        "Activate of this profile.";
    var LIMIT_FIELD_TIP = "Empty = computed from the speaker's power data. A " +
        "value here is your limiter for this speaker; it wins over the data and " +
        "is capped at the amp limit.";

    // Valid values for form selects (must match backend validation).
    var VALID_TYPES = ["bandpass", "horn", "open-baffle", "ported", "sealed", "transmission-line"];
    var VALID_ROLES = ["fullrange", "satellite", "subwoofer"];
    var VALID_FILTER_TYPES = ["fullrange", "highpass", "lowpass"];
    var VALID_POLARITIES = ["normal", "inverted"];
    // Crossover slopes and types the generator supports (F-374). Must equal
    // LR_SLOPES_DB_PER_OCT and CROSSOVER_TYPES in room_correction/crossover.py
    // (parity test: test_speaker_crossover_validation.py).
    var VALID_SLOPES = [24, 48];
    var VALID_XOVER_TYPES = ["linkwitz-riley"];
    var VALID_TOPOLOGIES = ["2way", "3way", "4way", "custom"];
    var VALID_TARGET_CURVES = ["flat", "harman", "pa"];

    // Topology templates: define default speaker rows per topology.
    // Each entry: { key, role, filter_type, channel }
    var TOPOLOGY_TEMPLATES = {
        "2way": {
            speakers: [
                { key: "sat_left",  role: "satellite",  filter_type: "highpass", channel: 0 },
                { key: "sat_right", role: "satellite",  filter_type: "highpass", channel: 1 },
                { key: "sub1",      role: "subwoofer",  filter_type: "lowpass",  channel: 2 },
                { key: "sub2",      role: "subwoofer",  filter_type: "lowpass",  channel: 3 }
            ],
            crossovers: [80],
            monitoring: { hp_left: 4, hp_right: 5, hp2_left: 6, hp2_right: 7 }
        },
        "3way": {
            speakers: [
                { key: "high_left",  role: "satellite",  filter_type: "highpass", channel: 0 },
                { key: "high_right", role: "satellite",  filter_type: "highpass", channel: 1 },
                { key: "mid_left",   role: "satellite",  filter_type: "fullrange", channel: 2 },
                { key: "mid_right",  role: "satellite",  filter_type: "fullrange", channel: 3 },
                { key: "sub1",       role: "subwoofer",  filter_type: "lowpass",  channel: 4 },
                { key: "sub2",       role: "subwoofer",  filter_type: "lowpass",  channel: 5 }
            ],
            crossovers: [200, 80],
            monitoring: { hp_left: 6, hp_right: 7, hp2_left: -1, hp2_right: -1 }
        },
        "4way": {
            speakers: [
                { key: "tweeter_left",  role: "satellite",  filter_type: "highpass", channel: 0 },
                { key: "tweeter_right", role: "satellite",  filter_type: "highpass", channel: 1 },
                { key: "mid_left",      role: "satellite",  filter_type: "fullrange", channel: 2 },
                { key: "mid_right",     role: "satellite",  filter_type: "fullrange", channel: 3 },
                { key: "midbass_left",  role: "satellite",  filter_type: "fullrange", channel: 4 },
                { key: "midbass_right", role: "satellite",  filter_type: "fullrange", channel: 5 },
                { key: "sub1",          role: "subwoofer",  filter_type: "lowpass",  channel: 6 },
                { key: "sub2",          role: "subwoofer",  filter_type: "lowpass",  channel: 7 }
            ],
            crossovers: [3000, 500, 80],
            monitoring: { hp_left: -1, hp_right: -1, hp2_left: -1, hp2_right: -1 }
        },
        "custom": {
            speakers: [
                { key: "speaker_1", role: "satellite", filter_type: "highpass", channel: 0 }
            ],
            crossovers: [80],
            monitoring: { hp_left: 4, hp_right: 5, hp2_left: 6, hp2_right: 7 }
        }
    };

    // -- State --

    var profiles = [];
    var identities = [];
    var currentDetail = null;
    var editMode = false;

    // -- Tooltip text (shared between detail and form views) --

    var TIPS = {
        sensitivity: "SPL output at 1W/1m. Used for gain staging and thermal ceiling calculation.",
        impedance: "Nominal impedance. Used for power and thermal calculations.",
        max_boost: "Maximum safe boost for this driver. D-009 safety: correction filters are cut-only, so this limits target curve boost. Default 0 (no boost allowed).",
        hpf: "Minimum safe frequency. A highpass protection filter is applied below this. For ported: use port tuning frequency. For sealed: use Fs.",
        max_power: "From the data sheet: continuous (RMS/AES) power, not peak or program.",
        port_tuning: "Port resonance frequency (ported enclosures only). Below this frequency, cone excursion increases rapidly.",
        filter_taps: "FIR filter length in samples. 16384 taps = 341ms at 48kHz, giving 2.9Hz frequency resolution. Lower values (8192) save CPU but reduce low-frequency correction quality.",
        target_curve: "Target frequency response for room correction. ISO 226 loudness compensation can be added via the SPL target setting."
    };

    // -- Helpers --

    function $(id) { return document.getElementById(id); }

    function escapeHtml(s) {
        var d = document.createElement("div");
        d.textContent = s;
        return d.innerHTML;
    }

    function setStatus(text, cls) {
        var el = $("spk-form-status");
        if (!el) return;
        el.textContent = text;
        el.className = cls ? ("spk-form-status " + cls) : "spk-form-status";
    }

    function setDetailStatus(text, cls) {
        var el = $("spk-detail-status");
        if (!el) return;
        el.textContent = text;
        el.className = cls ? ("spk-detail-status " + cls) : "spk-detail-status";
    }

    function showPanel(which) {
        var empty = $("spk-detail-empty");
        var detail = $("spk-detail-content");
        var form = $("spk-form-content");
        if (empty) empty.classList.toggle("hidden", which !== "empty");
        if (detail) detail.classList.toggle("hidden", which !== "detail");
        if (form) form.classList.toggle("hidden", which !== "form");
        editMode = which === "form";
    }

    // -- API calls --

    function fetchList(kind, callback) {
        fetch(API + "/" + kind)
            .then(function (r) {
                if (!r.ok) throw new Error("HTTP " + r.status);
                return r.json();
            })
            .then(function (data) { callback(null, data[kind] || []); })
            .catch(function (err) { callback(err, []); });
    }

    function fetchDetail(kind, name, callback) {
        fetch(API + "/" + kind + "/" + encodeURIComponent(name))
            .then(function (r) {
                if (!r.ok) throw new Error("HTTP " + r.status);
                return r.json();
            })
            .then(function (data) { callback(null, data); })
            .catch(function (err) { callback(err, null); });
    }

    function apiSave(kind, name, data, isCreate, callback) {
        var url = API + "/" + kind;
        var method = "POST";
        if (!isCreate) {
            url += "/" + encodeURIComponent(name);
            method = "PUT";
        }
        fetch(url, {
            method: method,
            headers: { "Content-Type": "application/json" },
            body: JSON.stringify(data)
        })
            .then(function (r) { return r.json().then(function (j) { return { status: r.status, body: j }; }); })
            .then(function (resp) {
                if (resp.status >= 200 && resp.status < 300) {
                    callback(null, resp.body);
                } else {
                    callback(new Error(resp.body.detail || resp.body.error || "Save failed"), null);
                }
            })
            .catch(function (err) { callback(err, null); });
    }

    function apiDelete(kind, name, callback) {
        fetch(API + "/" + kind + "/" + encodeURIComponent(name), { method: "DELETE" })
            .then(function (r) { return r.json().then(function (j) { return { status: r.status, body: j }; }); })
            .then(function (resp) {
                if (resp.status >= 200 && resp.status < 300) {
                    callback(null);
                } else {
                    callback(new Error(resp.body.detail || resp.body.error || "Delete failed"));
                }
            })
            .catch(function (err) { callback(err); });
    }

    // -- List rendering --

    function renderList(kind, items, containerId) {
        var container = $(containerId);
        if (!container) return;
        container.innerHTML = "";
        if (items.length === 0) {
            container.innerHTML = '<div class="spk-list-empty">No ' + kind + ' found.</div>';
            return;
        }
        for (var i = 0; i < items.length; i++) {
            var item = items[i];
            var row = document.createElement("div");
            row.className = "spk-list-item";
            if (currentDetail && currentDetail.kind === kind && currentDetail.name === item.name) {
                row.classList.add("spk-list-item--active");
            }
            row.setAttribute("data-kind", kind);
            row.setAttribute("data-name", item.name);
            row.textContent = item.display_name || item.name;
            row.addEventListener("click", onListItemClick);
            container.appendChild(row);
        }
    }

    function refreshLists() {
        fetchList("profiles", function (err, data) {
            profiles = err ? [] : data;
            renderList("profiles", profiles, "spk-profile-list");
        });
        fetchList("identities", function (err, data) {
            identities = err ? [] : data;
            renderList("identities", identities, "spk-identity-list");
        });
    }

    // -- Detail rendering --

    function renderIdentityDetail(data) {
        var body = $("spk-detail-body");
        if (!body) return;
        var html = '<div class="cfg-kv-grid">';
        html += kvRow("Name", data.name);
        html += kvRow("Type", data.type);
        html += kvRow("Impedance (\u03a9, nominal)", data.impedance_ohm + " \u03a9", TIPS.impedance);
        html += kvRow("Max Boost", data.max_boost_db + " dB", TIPS.max_boost);
        html += kvRow("HPF", data.mandatory_hpf_hz + " Hz", TIPS.hpf);
        if (data.manufacturer) html += kvRow("Manufacturer", data.manufacturer);
        if (data.model) html += kvRow("Model", data.model);
        if (data.sensitivity_db_spl != null) html += kvRow("Sensitivity", data.sensitivity_db_spl + " dB SPL", TIPS.sensitivity);
        if (data.max_power_watts != null) {
            html += kvRow("Power (W, continuous)", data.max_power_watts + " W", TIPS.max_power);
        }
        if (data.min_impedance_ohm != null) html += kvRow("Min. impedance", data.min_impedance_ohm + " Ohm");
        if (data.port_tuning_hz != null) html += kvRow("Port Tuning", data.port_tuning_hz + " Hz", TIPS.port_tuning);
        html += '</div>';
        if (data.max_power_watts == null) {
            // D-123: a fat warning on the identity itself.
            html = '<div class="lim-notice-banner" data-testid="identity-nodata-banner">\u26a0 ' +
                escapeHtml(NODATA_IDENTITY_TEXT.replace("{speaker}", data.name || "this speaker")) +
                '</div>' + html;
        }
        body.innerHTML = html;
    }

    // D-123: one line per notice (the Activate result: UX r4 §3, only the
    // no-data speakers without a user value).
    function renderNotices(notices, testid, kinds) {
        var html = "";
        for (var i = 0; i < (notices || []).length; i++) {
            var n = notices[i];
            if (kinds && kinds.indexOf(n.kind) < 0) continue;
            html += '<div class="lim-notice-line" data-testid="' + testid + '" data-kind="' +
                escapeHtml(n.kind) + '">\u26a0 ' + escapeHtml(n.text) + '</div>';
        }
        return html;
    }

    function fmtDb(x) { return (x != null && isFinite(x)) ? Number(x).toFixed(2) : "--"; }

    // UX r4 §2: at the TOP of the Speakers section, one amber box per no-data
    // speaker with its limiter field; a user-set speaker gets the smaller line.
    var boxesProfile = null;
    var lastLimiterResult = null;   // {name, text}: kept across re-renders

    function limiterField(n, idx) {
        var cap = fmtDb(n.cap_dbfs);
        var html = '<div class="lim-box-field">' +
            '<label for="spk-limit-in-' + idx + '">Limiter for ' + escapeHtml(n.speaker) +
            ' (dBFS)</label>' +
            '<input id="spk-limit-in-' + idx + '" type="number" step="0.1" max="' + cap + '"' +
            ' data-testid="spk-limiter-input" data-idx="' + idx + '"' +
            (n.dbfs != null && n.kind === "user_set" ? ' value="' + fmtDb(n.dbfs) + '"' : "") + '>' +
            '<span class="lim-box-hint">max ' + cap + ' dBFS (amp limit)</span>' +
            '<button type="button" class="spk-limit-set-btn" data-testid="spk-limiter-set"' +
            ' data-idx="' + idx + '">Set limiter</button></div>';
        if (n.field_note) {
            html += '<div class="lim-box-note" data-testid="spk-limiter-note">' +
                escapeHtml(n.field_note) + '</div>';
        }
        if (n.kind === "no_power_data") {
            html += '<div class="lim-box-alt">' + escapeHtml(LIMIT_ALT_TEXT) + '</div>';
        }
        html += '<div class="lim-box-result" data-testid="spk-limiter-result" id="spk-limit-res-' +
            idx + '"></div>';
        return html;
    }

    // F-637 (Arch): the Speakers tab edits `current`; while PipeWire still
    // runs an older generation, say so, so it never contradicts a
    // measurement (which uses the loaded one).
    // UX's final wording; <gN> = the generation PipeWire is still playing.
    var PENDING_RESTART_TEXT = "These values apply after the next audio engine " +
        "restart; until then the previous set ({gen}) is still playing.";
    var pendingRestart = false;
    var loadedGeneration = null;

    function renderLimiterBoxes(name, notices) {
        var holder = $("spk-nodata-boxes");
        if (!holder) return;
        boxesProfile = { name: name, notices: notices || [] };
        var html = pendingRestart && loadedGeneration ?
            '<div class="lim-notice-line c-warning" data-testid="spk-pending-restart">' +
            escapeHtml(PENDING_RESTART_TEXT.replace("{gen}", loadedGeneration)) +
            '</div>' : "";
        for (var i = 0; i < boxesProfile.notices.length; i++) {
            var n = boxesProfile.notices[i];
            if (n.kind === "no_power_data") {
                html += '<div class="lim-notice-banner" data-testid="spk-nodata-box" data-kind="no_power_data">' +
                    '\u26a0 ' + escapeHtml(n.text) + limiterField(n, i) + '</div>';
            } else if (n.kind === "user_set") {
                html += '<div class="lim-notice-line" data-testid="spk-userset-line" data-kind="user_set">' +
                    '\u270e ' + escapeHtml(n.text) +
                    ' <button type="button" class="spk-limit-change-btn" data-testid="spk-limiter-change"' +
                    ' data-idx="' + i + '">Change</button>' +
                    '<div class="hidden" id="spk-limit-edit-' + i + '">' + limiterField(n, i) + '</div></div>';
            }
        }
        if (lastLimiterResult && lastLimiterResult.name === name) {
            html += '<div class="lim-notice-line" data-testid="spk-limiter-saved">' +
                escapeHtml(lastLimiterResult.text) + '</div>';
        }
        holder.innerHTML = html;
        var sets = holder.querySelectorAll(".spk-limit-set-btn");
        for (var j = 0; j < sets.length; j++) sets[j].addEventListener("click", onSetLimiter);
        var chg = holder.querySelectorAll(".spk-limit-change-btn");
        for (var c = 0; c < chg.length; c++) {
            chg[c].addEventListener("click", function (ev) {
                var ed = $("spk-limit-edit-" + ev.currentTarget.getAttribute("data-idx"));
                if (ed) ed.classList.toggle("hidden");
            });
        }
    }

    function fetchJson(url, opts) {
        return fetch(url, opts).then(function (r) {
            return r.json().then(function (j) { return { status: r.status, body: j }; });
        });
    }

    // Set limiter: store the value in the profile's speaker entries (capped at
    // the amp limit, visibly), then publish it like Activate if this is the
    // active profile (team-lead (b)); otherwise it applies at its next Activate.
    function onSetLimiter(ev) {
        if (!boxesProfile) return;
        var idx = ev.currentTarget.getAttribute("data-idx");
        var n = boxesProfile.notices[idx];
        var input = $("spk-limit-in-" + idx);
        var res = $("spk-limit-res-" + idx);
        var name = boxesProfile.name;
        var v = parseFloat(input && input.value);
        if (!n || !isFinite(v)) {
            if (res) res.textContent = "Not saved: enter a number in dBFS.";
            return;
        }
        var msgs = [];
        if (n.cap_dbfs != null && v > n.cap_dbfs) {
            v = Number(fmtDb(n.cap_dbfs));
            msgs.push(LIMIT_CAPPED_TEXT.replace("{cap}", fmtDb(n.cap_dbfs)));
        }
        lastLimiterResult = null;
        if (res) res.textContent = "Saving...";
        fetchJson(API + "/profiles/" + encodeURIComponent(name))
            .then(function (got) {
                if (got.status !== 200) throw new Error(got.body.detail || "profile not found");
                var prof = got.body;
                for (var k = 0; k < (n.speaker_keys || []).length; k++) {
                    var spk = (prof.speakers || {})[n.speaker_keys[k]];
                    if (spk) spk.limiter_ceiling_override_dbfs = v;
                }
                return fetchJson(API + "/profiles/" + encodeURIComponent(name), {
                    method: "PUT", headers: { "Content-Type": "application/json" },
                    body: JSON.stringify(prof)
                });
            })
            .then(function (put) {
                if (put.status !== 200) {
                    throw new Error(put.body.detail || put.body.error || ("HTTP " + put.status));
                }
                return fetchJson(API + "/active-profile");
            })
            .then(function (act) {
                var finish = function (text) {
                    lastLimiterResult = { name: name, text: msgs.concat([text]).join(" ") };
                    if (currentDetail && currentDetail.kind === "profiles" && currentDetail.name === name) {
                        showDetail("profiles", name);
                    } else {
                        loadLimiterBoxes(name);
                    }
                };
                if (act.body && act.body.profile === name) {
                    if (res) res.textContent = msgs.concat(["Saved. Publishing..."]).join(" ");
                    activateProfile(name, finish);
                    return;
                }
                finish(LIMIT_SAVED_TEXT);
            })
            .catch(function (err) {
                if (res) res.textContent = "Not saved: " + err.message;
            });
    }

    // The boxes show the selected profile, else the active one.
    function loadLimiterBoxes(name) {
        var go = function (nm) {
            if (!nm) { renderLimiterBoxes(null, []); return; }
            fetchJson(API + "/profiles/" + encodeURIComponent(nm) + "/limiter-preview")
                .then(function (resp) {
                    renderLimiterBoxes(nm, resp.status === 200 ? resp.body.notices : []);
                })
                .catch(function () {});
        };
        fetchJson(API + "/active-profile")
            .then(function (act) {
                pendingRestart = !!(act.body && act.body.pending);
                loadedGeneration = (act.body && act.body.loaded_generation) || null;
                go(name || (act.body && act.body.profile));
            })
            .catch(function () { go(name); });
    }

    function loadLimiterPreview(name) {
        var holder = $("spk-limiter-preview");
        if (!holder) return;
        fetchJson(API + "/profiles/" + encodeURIComponent(name) + "/limiter-preview")
            .then(function (resp) {
                if (!currentDetail || currentDetail.name !== name) return;
                if (resp.status !== 200) {
                    holder.innerHTML = '<div class="lim-notice-line" data-testid="profile-limiter-error">' +
                        'Limiter values cannot be computed: ' +
                        escapeHtml(resp.body.detail || resp.body.error || "error") + '</div>';
                    return;
                }
                renderLimiterBoxes(name, resp.body.notices);
                var html = '<div class="spk-detail-sub-title">Limiters</div><div class="cfg-kv-grid">';
                var slots = resp.body.slots || {};
                var order = ["combined_left_hp.wav", "combined_right_hp.wav",
                             "combined_sub1_lp.wav", "combined_sub2_lp.wav"];
                var label = { "combined_left_hp.wav": "Left", "combined_right_hp.wav": "Right",
                              "combined_sub1_lp.wav": "Sub 1", "combined_sub2_lp.wav": "Sub 2" };
                for (var i = 0; i < order.length; i++) {
                    var e = slots[order[i]];
                    if (!e) continue;
                    var v;
                    if (e.limit === "no-data" || e.limit === "no-speaker") {
                        v = "silent (" + (e.limit === "no-data" ? "no power data" : "no speaker") + ")";
                    } else if (e.limit === "user-set") {
                        v = "\u270e set by you: " + fmtDb(e.dbfs) + " dBFS" +
                            (e.data_dbfs != null ? "; from data: " + fmtDb(e.data_dbfs) + " dBFS" : "");
                    } else {
                        v = fmtDb(e.dbfs) + " dBFS (" + (e.limit || "?") + ")";
                    }
                    v += " / amp limit " + fmtDb(e.amp_clip_cap_dbfs);
                    html += kvRow(label[order[i]] + (e.speaker ? " (" + e.speaker + ")" : ""), v);
                }
                html += '</div>';
                holder.innerHTML = html;
            })
            .catch(function () {});
    }

    function renderProfileDetail(data) {
        var body = $("spk-detail-body");
        if (!body) return;
        var html = '<div id="spk-limiter-preview" data-testid="profile-limiter-preview"></div>';
        html += '<div class="cfg-kv-grid">';
        html += kvRow("Name", data.name);
        html += kvRow("Topology", data.topology);
        if (data.description) html += kvRow("Description", data.description);
        html += '</div>';

        if (data.crossover) {
            html += '<div class="spk-detail-sub-title">Crossover</div>';
            html += '<div class="cfg-kv-grid">';
            var freqDisplay = Array.isArray(data.crossover.frequency_hz)
                ? data.crossover.frequency_hz.join(" / ") + " Hz"
                : data.crossover.frequency_hz + " Hz";
            html += kvRow("Frequency", freqDisplay);
            html += kvRow("Slope", data.crossover.slope_db_per_oct + " dB/oct");
            html += kvRow("Type", data.crossover.type);
            html += '</div>';
        }

        if (data.speakers) {
            html += '<div class="spk-detail-sub-title">Speakers</div>';
            var keys = Object.keys(data.speakers);
            for (var i = 0; i < keys.length; i++) {
                var k = keys[i];
                var s = data.speakers[k];
                html += '<div class="spk-speaker-chip">';
                html += '<span class="spk-chip-name">' + escapeHtml(k) + '</span>';
                html += '<span class="spk-chip-info">' +
                    escapeHtml(s.identity || "--") + " / ch" + (s.channel != null ? s.channel : "?") +
                    " / " + escapeHtml(s.role || "--");
                if (s.delay_ms) html += " / " + s.delay_ms + "ms";
                if (s.polarity === "inverted") html += " / INV";
                if (s.limiter_ceiling_override_dbfs != null) {
                    html += " / \u270e limiter set by you: " + s.limiter_ceiling_override_dbfs + " dBFS";
                }
                html += '</span>';
                html += '</div>';
            }
        }

        if (data.monitoring) {
            html += '<div class="spk-detail-sub-title">Monitoring</div>';
            html += '<div class="cfg-kv-grid">';
            var m = data.monitoring;
            if (m.hp_left != null) html += kvRow("HP Left", "ch" + m.hp_left);
            if (m.hp_right != null) html += kvRow("HP Right", "ch" + m.hp_right);
            if (m.hp2_left != null) html += kvRow("IEM Left", "ch" + m.hp2_left);
            if (m.hp2_right != null) html += kvRow("IEM Right", "ch" + m.hp2_right);
            html += '</div>';
        }

        if (data.gain_staging) {
            html += '<div class="spk-detail-sub-title">Gain Staging</div>';
            html += '<div class="cfg-kv-grid">';
            var gs = data.gain_staging;
            if (gs.global_attenuation_db != null) html += kvRow("Global Atten.", gs.global_attenuation_db + " dB");
            for (var role in gs) {
                if (role === "global_attenuation_db") continue;
                if (typeof gs[role] === "object") {
                    html += kvRow(role + " headroom", gs[role].headroom_db + " dB");
                    html += kvRow(role + " pwr limit", gs[role].power_limit_db + " dB");
                }
            }
            html += '</div>';
        }

        if (data.filter_taps) {
            html += '<div class="spk-detail-sub-title">Filter</div>';
            html += '<div class="cfg-kv-grid">';
            html += kvRow("Taps", String(data.filter_taps), TIPS.filter_taps);
            if (data.target_curve) html += kvRow("Target", data.target_curve, TIPS.target_curve);
            html += '</div>';
        }

        body.innerHTML = html;
    }

    function kvRow(label, value, tooltip) {
        var helpHtml = tooltip
            ? ' <span class="spk-help" data-tip="' + escapeHtml(tooltip) + '" tabindex="0">?</span>'
            : '';
        return '<div class="cfg-kv-item"><span class="cfg-kv-label">' +
            escapeHtml(label) + helpHtml + '</span><span class="cfg-kv-value">' +
            escapeHtml(String(value != null ? value : "--")) + '</span></div>';
    }

    function showDetail(kind, name) {
        fetchDetail(kind, name, function (err, data) {
            if (err || !data) {
                showPanel("empty");
                return;
            }
            currentDetail = { kind: kind, name: name, data: data };
            var title = $("spk-detail-title");
            var badge = $("spk-detail-badge");
            if (title) title.textContent = data.name || name;
            if (badge) {
                badge.textContent = kind === "profiles" ? "PROFILE" : "IDENTITY";
                badge.className = "spk-detail-type-badge spk-badge--" +
                    (kind === "profiles" ? "profile" : "identity");
            }
            if (kind === "identities") {
                renderIdentityDetail(data);
            } else {
                renderProfileDetail(data);
                loadLimiterPreview(name);
            }
            var activateBtn = $("spk-activate-btn");
            if (activateBtn) activateBtn.classList.toggle("hidden", kind !== "profiles");
            var detailStatus = $("spk-detail-status");
            if (detailStatus) { detailStatus.textContent = ""; detailStatus.className = "spk-detail-status"; }
            showPanel("detail");
            refreshListHighlight();
        });
    }

    function refreshListHighlight() {
        var items = document.querySelectorAll(".spk-list-item");
        for (var i = 0; i < items.length; i++) {
            var el = items[i];
            var match = currentDetail &&
                el.getAttribute("data-kind") === currentDetail.kind &&
                el.getAttribute("data-name") === currentDetail.name;
            el.classList.toggle("spk-list-item--active", !!match);
        }
    }

    // =========================================================================
    // Identity form
    // =========================================================================

    function showIdentityForm(data, isCreate) {
        var title = $("spk-form-title");
        if (title) title.textContent = isCreate ? "New Identity" : "Edit Identity";

        var body = $("spk-form-body");
        if (!body) return;
        var d = data || {};

        var html = '';
        html += formInput("spk-f-name", "Name", "text", d.name || "");
        html += formSelect("spk-f-type", "Type", VALID_TYPES, d.type || "sealed");
        html += formInput("spk-f-sensitivity", "Sensitivity (dB SPL)", "number",
            d.sensitivity_db_spl != null ? d.sensitivity_db_spl : "",
            "SPL output at 1W/1m. Used for gain staging and thermal ceiling calculation. Required \u2014 measure near-field if unknown.");
        html += formInput("spk-f-impedance", "Impedance (\u03a9, nominal)", "number",
            d.impedance_ohm != null ? d.impedance_ohm : 8,
            "Nominal impedance. Used for power and thermal calculations. Required \u2014 check driver label or measure.");
        html += formInput("spk-f-max-boost", "Max Boost (dB)", "number",
            d.max_boost_db != null ? d.max_boost_db : 0,
            "Maximum safe boost for this driver. D-009 safety: correction filters are cut-only, so this limits target curve boost. Default 0 (no boost allowed).");
        html += formInput("spk-f-hpf", "Mandatory HPF (Hz)", "number",
            d.mandatory_hpf_hz != null ? d.mandatory_hpf_hz : 20,
            "Minimum safe frequency. A highpass protection filter is applied below this. For ported: use port tuning frequency. For sealed: use Fs. Critical for driver safety.");
        html += formInput("spk-f-max-power", "Power (W, continuous)", "number",
            d.max_power_watts != null ? d.max_power_watts : "",
            TIPS.max_power);
        html += formInput("spk-f-port-tuning", "Port Tuning (Hz)", "number",
            d.port_tuning_hz != null ? d.port_tuning_hz : "",
            "Port resonance frequency (ported enclosures only). Below this frequency, cone excursion increases rapidly. Sets mandatory HPF if not overridden. Leave blank for sealed enclosures.");
        html += formInput("spk-f-manufacturer", "Manufacturer", "text", d.manufacturer || "");
        html += formInput("spk-f-model", "Model", "text", d.model || "");
        body.innerHTML = html;

        showPanel("form");
        setStatus("", "");

        var saveBtn = $("spk-save-btn");
        if (saveBtn) {
            saveBtn.onclick = function () {
                var payload = {
                    name: $("spk-f-name").value.trim(),
                    type: $("spk-f-type").value,
                    sensitivity_db_spl: parseFloat($("spk-f-sensitivity").value),
                    impedance_ohm: parseFloat($("spk-f-impedance").value),
                    max_boost_db: parseFloat($("spk-f-max-boost").value),
                    mandatory_hpf_hz: parseFloat($("spk-f-hpf").value)
                };
                var mfr = $("spk-f-manufacturer").value.trim();
                var model = $("spk-f-model").value.trim();
                if (mfr) payload.manufacturer = mfr;
                if (model) payload.model = model;
                var maxPow = $("spk-f-max-power").value.trim();
                payload.max_power_watts = maxPow ? parseFloat(maxPow) : null;
                // D-123: keep the identity's other fields (e.g. compensation_eq,
                // power_limit_note) when only the form's fields change.
                if (!isCreate) {
                    var formKeys = ["name", "type", "sensitivity_db_spl", "impedance_ohm",
                        "max_boost_db", "mandatory_hpf_hz", "manufacturer", "model",
                        "max_power_watts", "port_tuning_hz"];
                    for (var key in d) {
                        if (formKeys.indexOf(key) < 0 && !(key in payload)) payload[key] = d[key];
                    }
                }
                var portTune = $("spk-f-port-tuning").value.trim();
                if (portTune) payload.port_tuning_hz = parseFloat(portTune);

                saveBtn.disabled = true;
                setStatus("Saving...", "c-warning");
                var slug = isCreate ? null : currentDetail.name;
                apiSave("identities", slug, payload, isCreate, function (err) {
                    saveBtn.disabled = false;
                    if (err) {
                        setStatus("Error: " + err.message, "c-danger");
                        return;
                    }
                    setStatus("Saved", "c-safe");
                    refreshLists();
                    var savedName = slug || slugify(payload.name);
                    showDetail("identities", savedName);
                });
            };
        }
    }

    // =========================================================================
    // Profile form — topology-aware (T-089-6)
    // =========================================================================

    var speakerRowId = 0;

    function showProfileForm(data, isCreate) {
        var title = $("spk-form-title");
        if (title) title.textContent = isCreate ? "New Profile" : "Edit Profile";

        var body = $("spk-form-body");
        if (!body) return;
        var d = data || {};
        var xover = d.crossover || {};

        // Detect topology from existing data or default.
        var topo = d.topology || "2way";
        if (VALID_TOPOLOGIES.indexOf(topo) === -1) topo = "custom";

        var html = '';
        html += formInput("spk-f-pname", "Name", "text", d.name || "");
        html += formSelect("spk-f-topology", "Topology", VALID_TOPOLOGIES, topo);
        html += formInput("spk-f-desc", "Description", "text", d.description || "");

        // Channel budget counter
        html += '<div class="spk-channel-budget" id="spk-channel-budget">' +
            '<span class="spk-budget-label">Channel Budget:</span> ' +
            '<span class="spk-budget-value" id="spk-budget-value">0 / ' + MAX_CHANNELS + '</span>' +
            '</div>';

        // Crossover section
        html += '<div class="spk-form-sub-title">Crossover</div>';
        html += '<div id="spk-f-xover-container"></div>';

        // Speakers section
        html += '<div class="spk-form-sub-title">Speakers</div>';
        // D-123: each row's last field is the speaker's limiter (dBFS, empty =
        // computed from its power data); the no-data boxes at the top of the
        // section carry the field note.
        html += '<div id="spk-f-speakers-container"></div>';
        html += '<button class="spk-add-speaker-btn" id="spk-f-add-speaker" type="button">+ ADD SPEAKER</button>';

        // Monitoring section
        html += '<div class="spk-form-sub-title">Monitoring</div>';
        html += '<div class="spk-monitoring-warning hidden" id="spk-monitoring-warning">' +
            'All 8 channels used by speakers. No headphone or IEM monitoring available.</div>';
        html += '<div id="spk-f-monitoring-container"></div>';

        // Gain staging section
        html += '<div class="spk-form-sub-title">Gain Staging</div>';
        html += '<div id="spk-f-gainstaging-container"></div>';

        // Filter settings
        html += '<div class="spk-form-sub-title">Filter Settings</div>';
        html += formInput("spk-f-taps", "Filter Taps", "number", d.filter_taps || 16384,
            "FIR filter length in samples. 16384 taps = 341ms at 48kHz, giving 2.9Hz frequency resolution. Lower values (8192) save CPU but reduce low-frequency correction quality.");
        html += formSelect("spk-f-target", "Target Curve", VALID_TARGET_CURVES, d.target_curve || "flat");

        body.innerHTML = html;

        // Build crossover inputs.
        buildCrossoverInputs(topo, xover);

        // Populate speakers: use existing data or template defaults.
        var speakerKeys = d.speakers ? Object.keys(d.speakers) : [];
        if (speakerKeys.length > 0) {
            for (var i = 0; i < speakerKeys.length; i++) {
                addSpeakerRow(speakerKeys[i], d.speakers[speakerKeys[i]]);
            }
        } else {
            applyTopologyTemplate(topo);
        }

        // Build monitoring inputs.
        buildMonitoringInputs(d.monitoring);

        // Build gain staging inputs.
        buildGainStagingInputs(d.gain_staging);

        // Wire topology change handler.
        var topoSelect = $("spk-f-topology");
        if (topoSelect) {
            topoSelect.addEventListener("change", function () {
                var newTopo = topoSelect.value;
                var container = $("spk-f-speakers-container");
                if (container) container.innerHTML = "";
                applyTopologyTemplate(newTopo);
                buildCrossoverInputs(newTopo, {});
                buildMonitoringInputs(TOPOLOGY_TEMPLATES[newTopo] ?
                    TOPOLOGY_TEMPLATES[newTopo].monitoring : null);
                updateChannelBudget();
            });
        }

        // Wire add speaker button.
        $("spk-f-add-speaker").addEventListener("click", function () {
            addSpeakerRow("speaker_" + Date.now(), { identity: "", role: "satellite", channel: 0 });
            updateChannelBudget();
        });

        updateChannelBudget();
        showPanel("form");
        setStatus("", "");

        // Wire save button.
        var saveBtn = $("spk-save-btn");
        if (saveBtn) {
            saveBtn.onclick = function () {
                var payload = collectProfilePayload();
                if (!payload) return; // validation failed

                saveBtn.disabled = true;
                setStatus("Saving...", "c-warning");
                var slug = isCreate ? null : currentDetail.name;
                apiSave("profiles", slug, payload, isCreate, function (err) {
                    saveBtn.disabled = false;
                    if (err) {
                        setStatus("Error: " + err.message, "c-danger");
                        return;
                    }
                    setStatus("Saved", "c-safe");
                    refreshLists();
                    var savedName = slug || slugify(payload.name);
                    showDetail("profiles", savedName);
                });
            };
        }
    }

    // -- Crossover inputs --

    // Stored crossover values the form was opened with (F-374): an
    // unsupported value is sent back unchanged, never coerced.
    var storedXover = {};

    function buildCrossoverInputs(topo, xover) {
        var container = $("spk-f-xover-container");
        if (!container) return;
        container.innerHTML = "";

        var template = TOPOLOGY_TEMPLATES[topo];
        var freqs = (template && template.crossovers) || [80];
        var existingFreqs = xover.frequency_hz;
        if (existingFreqs != null && !Array.isArray(existingFreqs)) {
            existingFreqs = [existingFreqs];
        }

        // For 2-way: single crossover. For 3-way: 2 crossovers. For 4-way: 3.
        var labels;
        if (freqs.length === 1) {
            labels = ["Frequency (Hz)"];
        } else if (freqs.length === 2) {
            labels = ["High/Mid (Hz)", "Mid/Low (Hz)"];
        } else {
            labels = [];
            for (var i = 0; i < freqs.length; i++) {
                labels.push("Crossover " + (i + 1) + " (Hz)");
            }
        }

        for (var j = 0; j < freqs.length; j++) {
            var val = existingFreqs && existingFreqs[j] ? existingFreqs[j] : freqs[j];
            var row = document.createElement("div");
            row.className = "spk-form-row";
            row.innerHTML =
                '<label class="spk-form-label">' + escapeHtml(labels[j]) + '</label>' +
                '<input class="spk-form-input spk-f-xfreq" type="number" value="' + val + '" min="20" max="20000">';
            container.appendChild(row);
        }

        // Slope (shared across all crossover points).
        var slope = xover.slope_db_per_oct != null ? xover.slope_db_per_oct : 48;
        var xtype = xover.type != null ? xover.type : "linkwitz-riley";
        storedXover = { slope: slope, type: xtype };
        var slopeLabels = [];
        for (var s = 0; s < VALID_SLOPES.length; s++) {
            slopeLabels.push(VALID_SLOPES[s] + " dB/oct");
        }
        container.appendChild(crossoverSelectRow("spk-f-xslope", "Slope",
            VALID_SLOPES, slopeLabels, slope, slope + " dB/oct",
            "Not supported: choose 24 (LR4) or 48 (LR8)"));

        // Type.
        container.appendChild(crossoverSelectRow("spk-f-xtype", "Type",
            VALID_XOVER_TYPES, VALID_XOVER_TYPES, xtype, String(xtype),
            "Not supported: choose linkwitz-riley"));
    }

    // Select row for a crossover field. A stored value outside *values* is
    // kept as a selected, disabled "(not supported)" option with an inline
    // note, so the form never silently rewrites it (F-374); saving then
    // returns the generator's error until a supported value is picked.
    function crossoverSelectRow(id, label, values, labels, current, currentLabel, note) {
        var supported = false;
        var opts = "";
        for (var i = 0; i < values.length; i++) {
            var sel = values[i] === current ? " selected" : "";
            if (sel) supported = true;
            opts += '<option value="' + escapeHtml(String(values[i])) + '"' + sel + '>' +
                escapeHtml(labels[i]) + '</option>';
        }
        if (!supported) {
            opts = '<option value="' + escapeHtml(String(current)) + '" selected disabled>' +
                escapeHtml(currentLabel + " (not supported)") + '</option>' + opts;
        }
        var row = document.createElement("div");
        row.className = "spk-form-row";
        row.innerHTML =
            '<label class="spk-form-label" for="' + id + '">' + escapeHtml(label) + '</label>' +
            '<select class="spk-form-input" id="' + id + '">' + opts + '</select>' +
            (supported ? '' :
                '<span class="spk-form-note c-danger" id="' + id + '-note">' +
                escapeHtml(note) + '</span>');
        if (!supported) {
            row.querySelector("select").addEventListener("change", function () {
                var noteEl = row.querySelector(".spk-form-note");
                if (noteEl) noteEl.classList.add("hidden");
            });
        }
        return row;
    }

    // -- Topology template application --

    function applyTopologyTemplate(topo) {
        var template = TOPOLOGY_TEMPLATES[topo];
        if (!template) template = TOPOLOGY_TEMPLATES["custom"];
        for (var i = 0; i < template.speakers.length; i++) {
            var s = template.speakers[i];
            addSpeakerRow(s.key, {
                identity: "", role: s.role, channel: s.channel,
                filter_type: s.filter_type, polarity: "normal", delay_ms: 0
            });
        }
    }

    // -- Speaker rows --

    function addSpeakerRow(key, spk) {
        var container = $("spk-f-speakers-container");
        if (!container) return;
        var id = "spk-r-" + (++speakerRowId);

        var row = document.createElement("div");
        row.className = "spk-speaker-form-row";
        row.id = id;

        var identityOpts = '<option value="">-- select --</option>';
        for (var i = 0; i < identities.length; i++) {
            var sel = identities[i].name === (spk.identity || "") ? " selected" : "";
            identityOpts += '<option value="' + escapeHtml(identities[i].name) + '"' + sel + '>' +
                escapeHtml(identities[i].display_name || identities[i].name) + '</option>';
        }

        row.innerHTML =
            '<input class="spk-f-spk-key" type="text" value="' + escapeHtml(key) + '" placeholder="key" title="Speaker key">' +
            '<select class="spk-f-spk-identity" title="Identity">' + identityOpts + '</select>' +
            buildSelectHtml("spk-f-spk-role", VALID_ROLES, spk.role || "satellite") +
            '<input class="spk-f-spk-channel" type="number" min="0" max="7" value="' +
                (spk.channel != null ? spk.channel : 0) + '" title="Channel">' +
            buildSelectHtml("spk-f-spk-filter", VALID_FILTER_TYPES, spk.filter_type || "highpass") +
            buildSelectHtml("spk-f-spk-polarity", VALID_POLARITIES, spk.polarity || "normal") +
            '<input class="spk-f-spk-delay" type="number" min="0" max="100" step="0.01" value="' +
                (spk.delay_ms || 0) + '" title="Delay (ms)" placeholder="ms">' +
            '<input class="spk-f-spk-ceiling" type="number" max="0" step="0.1" value="' +
                (spk.limiter_ceiling_override_dbfs != null ? spk.limiter_ceiling_override_dbfs : "") +
                '" title="' + escapeHtml("Limiter (dBFS): " + LIMIT_FIELD_TIP) +
                '" placeholder="limiter dBFS" data-testid="spk-override-input">' +
            '<button class="spk-remove-speaker-btn" type="button" title="Remove">X</button>';

        // Wire remove button and channel change.
        row.querySelector(".spk-remove-speaker-btn").addEventListener("click", function () {
            row.remove();
            updateChannelBudget();
        });
        row.querySelector(".spk-f-spk-channel").addEventListener("change", function () {
            updateChannelBudget();
        });

        container.appendChild(row);
    }

    function collectSpeakers() {
        var container = $("spk-f-speakers-container");
        if (!container) return {};
        var rows = container.querySelectorAll(".spk-speaker-form-row");
        var result = {};
        for (var i = 0; i < rows.length; i++) {
            var r = rows[i];
            var key = r.querySelector(".spk-f-spk-key").value.trim() || ("speaker_" + i);
            var spk = {
                identity: r.querySelector(".spk-f-spk-identity").value,
                role: r.querySelector(".spk-f-spk-role").value,
                channel: parseInt(r.querySelector(".spk-f-spk-channel").value, 10),
                filter_type: r.querySelector(".spk-f-spk-filter").value,
                polarity: r.querySelector(".spk-f-spk-polarity").value
            };
            var delay = parseFloat(r.querySelector(".spk-f-spk-delay").value);
            if (delay > 0) spk.delay_ms = delay;
            var ceil = r.querySelector(".spk-f-spk-ceiling").value.trim();
            if (ceil !== "") spk.limiter_ceiling_override_dbfs = parseFloat(ceil);
            result[key] = spk;
        }
        return result;
    }

    // -- Channel budget --

    function updateChannelBudget() {
        var usedSet = {};
        var container = $("spk-f-speakers-container");
        if (container) {
            var chInputs = container.querySelectorAll(".spk-f-spk-channel");
            for (var i = 0; i < chInputs.length; i++) {
                usedSet[chInputs[i].value] = true;
            }
        }
        // Also count monitoring channels.
        var monContainer = $("spk-f-monitoring-container");
        if (monContainer) {
            var monInputs = monContainer.querySelectorAll(".spk-f-mon-channel");
            for (var j = 0; j < monInputs.length; j++) {
                var v = parseInt(monInputs[j].value, 10);
                if (v >= 0) usedSet[v] = true;
            }
        }

        var count = Object.keys(usedSet).length;
        var budgetEl = $("spk-budget-value");
        if (budgetEl) {
            budgetEl.textContent = count + " / " + MAX_CHANNELS;
            budgetEl.className = "spk-budget-value" +
                (count > MAX_CHANNELS ? " c-danger" : count === MAX_CHANNELS ? " c-warning" : " c-safe");
        }

        // Show/hide monitoring warning.
        var warn = $("spk-monitoring-warning");
        if (warn) {
            var speakerCount = container ?
                container.querySelectorAll(".spk-f-spk-channel").length : 0;
            warn.classList.toggle("hidden", speakerCount < MAX_CHANNELS);
        }
    }

    // -- Monitoring inputs --

    function buildMonitoringInputs(mon) {
        var container = $("spk-f-monitoring-container");
        if (!container) return;
        container.innerHTML = "";
        var m = mon || { hp_left: 4, hp_right: 5, hp2_left: 6, hp2_right: 7 };

        var fields = [
            { key: "hp_left",  label: "HP Left" },
            { key: "hp_right", label: "HP Right" },
            { key: "hp2_left", label: "IEM Left" },
            { key: "hp2_right", label: "IEM Right" }
        ];

        for (var i = 0; i < fields.length; i++) {
            var f = fields[i];
            var val = m[f.key] != null ? m[f.key] : -1;
            var row = document.createElement("div");
            row.className = "spk-form-row";
            row.innerHTML =
                '<label class="spk-form-label">' + escapeHtml(f.label) + '</label>' +
                '<input class="spk-form-input spk-f-mon-channel" type="number" min="-1" max="7" value="' +
                val + '" data-mon-key="' + f.key + '" title="Channel (-1 = none)">';
            row.querySelector(".spk-f-mon-channel").addEventListener("change", function () {
                updateChannelBudget();
            });
            container.appendChild(row);
        }
    }

    function collectMonitoring() {
        var container = $("spk-f-monitoring-container");
        if (!container) return null;
        var inputs = container.querySelectorAll(".spk-f-mon-channel");
        var result = {};
        var hasAny = false;
        for (var i = 0; i < inputs.length; i++) {
            var key = inputs[i].getAttribute("data-mon-key");
            var val = parseInt(inputs[i].value, 10);
            if (val >= 0) {
                result[key] = val;
                hasAny = true;
            }
        }
        return hasAny ? result : null;
    }

    // -- Gain staging inputs --

    function buildGainStagingInputs(gs) {
        var container = $("spk-f-gainstaging-container");
        if (!container) return;
        container.innerHTML = "";
        var g = gs || {};

        // Per-role gain staging: satellite + subwoofer.
        var roles = ["satellite", "subwoofer"];
        for (var i = 0; i < roles.length; i++) {
            var role = roles[i];
            var rd = g[role] || {};
            var group = document.createElement("div");
            group.className = "spk-gs-group";
            group.setAttribute("data-gs-role", role);
            group.innerHTML =
                '<span class="spk-gs-role-label">' + escapeHtml(role) + '</span>' +
                '<div class="spk-form-row">' +
                '<label class="spk-form-label">Headroom (dB)</label>' +
                '<input class="spk-form-input spk-f-gs-headroom" type="number" step="0.5" value="' +
                    (rd.headroom_db != null ? rd.headroom_db : -7.0) + '">' +
                '</div>' +
                '<div class="spk-form-row">' +
                '<label class="spk-form-label">Power Limit (dB)</label>' +
                '<input class="spk-form-input spk-f-gs-powerlimit" type="number" step="0.5" value="' +
                    (rd.power_limit_db != null ? rd.power_limit_db : -24.0) + '">' +
                '</div>';
            container.appendChild(group);
        }
    }

    function collectGainStaging() {
        var container = $("spk-f-gainstaging-container");
        if (!container) return null;
        var groups = container.querySelectorAll(".spk-gs-group");
        var result = {};
        for (var i = 0; i < groups.length; i++) {
            var role = groups[i].getAttribute("data-gs-role");
            var headroom = parseFloat(groups[i].querySelector(".spk-f-gs-headroom").value);
            var powerLimit = parseFloat(groups[i].querySelector(".spk-f-gs-powerlimit").value);
            result[role] = {
                headroom_db: headroom,
                power_limit_db: powerLimit
            };
        }
        return Object.keys(result).length > 0 ? result : null;
    }

    // Selected crossover value; the stored value itself while the
    // disabled "(not supported)" option is still selected (F-374).
    function xoverValue(id, key, parse) {
        var sel = $(id);
        var opt = sel.options[sel.selectedIndex];
        if (!opt || opt.disabled) return storedXover[key];
        return parse(sel.value);
    }

    // -- Collect full profile payload --

    function collectProfilePayload() {
        var name = $("spk-f-pname").value.trim();
        if (!name) {
            setStatus("Name is required", "c-danger");
            return null;
        }

        var speakers = collectSpeakers();
        if (Object.keys(speakers).length === 0) {
            setStatus("At least one speaker is required", "c-danger");
            return null;
        }

        // Collect crossover frequencies.
        var freqInputs = document.querySelectorAll("#spk-f-xover-container .spk-f-xfreq");
        var freqs = [];
        for (var i = 0; i < freqInputs.length; i++) {
            freqs.push(parseFloat(freqInputs[i].value));
        }

        var payload = {
            name: name,
            topology: $("spk-f-topology").value,
            crossover: {
                frequency_hz: freqs.length === 1 ? (freqs[0] || 80) : freqs.sort(function(a, b) { return a - b; }),
                slope_db_per_oct: xoverValue("spk-f-xslope", "slope", Number),
                type: xoverValue("spk-f-xtype", "type", String)
            },
            speakers: speakers
        };

        var desc = $("spk-f-desc").value.trim();
        if (desc) payload.description = desc;

        var monitoring = collectMonitoring();
        if (monitoring) payload.monitoring = monitoring;

        var gainStaging = collectGainStaging();
        if (gainStaging) payload.gain_staging = gainStaging;

        var taps = parseInt($("spk-f-taps").value, 10);
        if (taps > 0) payload.filter_taps = taps;

        var target = $("spk-f-target").value.trim();
        if (target) payload.target_curve = target;

        return payload;
    }

    // -- Form helpers --

    function formInput(id, label, type, value, tooltip) {
        var helpHtml = tooltip
            ? ' <span class="spk-help" data-tip="' + escapeHtml(tooltip) + '" tabindex="0">?</span>'
            : '';
        return '<div class="spk-form-row">' +
            '<label class="spk-form-label" for="' + id + '">' + escapeHtml(label) + helpHtml + '</label>' +
            '<input class="spk-form-input" id="' + id + '" type="' + type + '" value="' +
            escapeHtml(String(value != null ? value : "")) + '">' +
            '</div>';
    }

    function formSelect(id, label, options, selected) {
        var opts = "";
        for (var i = 0; i < options.length; i++) {
            var sel = options[i] === selected ? " selected" : "";
            opts += '<option value="' + escapeHtml(options[i]) + '"' + sel + '>' +
                escapeHtml(options[i]) + '</option>';
        }
        return '<div class="spk-form-row">' +
            '<label class="spk-form-label" for="' + id + '">' + escapeHtml(label) + '</label>' +
            '<select class="spk-form-input" id="' + id + '">' + opts + '</select>' +
            '</div>';
    }

    function buildSelectHtml(cls, options, selected) {
        var opts = "";
        for (var i = 0; i < options.length; i++) {
            var sel = options[i] === selected ? " selected" : "";
            opts += '<option value="' + escapeHtml(options[i]) + '"' + sel + '>' +
                escapeHtml(options[i]) + '</option>';
        }
        return '<select class="' + cls + '">' + opts + '</select>';
    }

    function slugify(name) {
        return name.toLowerCase().trim().replace(/[^a-z0-9]+/g, "-").replace(/^-|-$/g, "") || "unnamed";
    }

    // -- Event handlers --

    function onListItemClick() {
        var kind = this.getAttribute("data-kind");
        var name = this.getAttribute("data-name");
        showDetail(kind, name);
    }

    function bindEvents() {
        var addProfile = $("spk-add-profile");
        if (addProfile) {
            addProfile.addEventListener("click", function () {
                currentDetail = null;
                showProfileForm(null, true);
            });
        }

        var addIdentity = $("spk-add-identity");
        if (addIdentity) {
            addIdentity.addEventListener("click", function () {
                currentDetail = null;
                showIdentityForm(null, true);
            });
        }

        var editBtn = $("spk-edit-btn");
        if (editBtn) {
            editBtn.addEventListener("click", function () {
                if (!currentDetail) return;
                if (currentDetail.kind === "identities") {
                    showIdentityForm(currentDetail.data, false);
                } else {
                    showProfileForm(currentDetail.data, false);
                }
            });
        }

        var deleteBtn = $("spk-delete-btn");
        if (deleteBtn) {
            deleteBtn.addEventListener("click", function () {
                if (!currentDetail) return;
                var msg = "Delete " + (currentDetail.kind === "profiles" ? "profile" : "identity") +
                    " '" + (currentDetail.data.name || currentDetail.name) + "'?";
                if (!window.confirm(msg)) return;
                apiDelete(currentDetail.kind, currentDetail.name, function (err) {
                    if (err) {
                        window.alert("Delete failed: " + err.message);
                        return;
                    }
                    currentDetail = null;
                    showPanel("empty");
                    refreshLists();
                });
            });
        }

        var activateBtn = $("spk-activate-btn");
        if (activateBtn) {
            activateBtn.addEventListener("click", function () {
                if (!currentDetail || currentDetail.kind !== "profiles") return;
                activateProfile(currentDetail.name);
            });
        }

        var cancelBtn = $("spk-cancel-btn");
        if (cancelBtn) {
            cancelBtn.addEventListener("click", function () {
                if (currentDetail) {
                    showDetail(currentDetail.kind, currentDetail.name);
                } else {
                    showPanel("empty");
                }
            });
        }
    }

    // Activate (also used by D-123's Set limiter on the active profile):
    // publish the profile as a new generation. ``onDone(text)`` gets the
    // result line.
    function activateProfile(name, onDone) {
        var activateBtn = $("spk-activate-btn");
        if (activateBtn) activateBtn.disabled = true;
        setDetailStatus("Activating...", "c-warning");
        var done = function (text) { if (onDone) onDone(text); };
        fetchJson(API + "/profiles/" + encodeURIComponent(name) + "/activate", { method: "POST" })
            .then(function (resp) {
                if (activateBtn) activateBtn.disabled = false;
                if (resp.body.activated) {
                    var disp = resp.body.display_name || name;
                    // F-348: a new filter generation; it takes effect at the
                    // audio-engine restart (the existing Filters "Amps off? +
                    // restart" prompt). UX F1 (#99): amber until then.
                    var text = "Stored " + disp + " as " + resp.body.generation +
                        ". It takes effect after the audio engine restart (see " +
                        "Filters below). Outputs are muted.";
                    setDetailStatus(text, "c-warning");
                    // D-123 (UX r4 §3): one amber line per no-data speaker.
                    var st = $("spk-detail-status");
                    if (st && resp.body.limiter_notices && resp.body.limiter_notices.length) {
                        st.insertAdjacentHTML("beforeend", renderNotices(
                            resp.body.limiter_notices, "activate-limiter-notice", ["no_power_data"]));
                    }
                    document.dispatchEvent(new CustomEvent("pi-audio-gains-changed"));
                    document.dispatchEvent(new CustomEvent("pi-audio-filters-changed",
                        { detail: { generation: resp.body.generation } }));
                    done(text);
                } else if (resp.body.error === "mute_failed") {
                    // F-439 W4 (UX 695b493d): nothing was applied.
                    setDetailStatus(MUTE_FAILED_TEXT, "c-danger");
                    done(MUTE_FAILED_TEXT);
                } else {
                    var errMsg = "Error: " + (resp.body.detail || resp.body.error || "Activation failed");
                    setDetailStatus(errMsg, "c-danger");
                    done(errMsg);
                }
            })
            .catch(function (err) {
                if (activateBtn) activateBtn.disabled = false;
                setDetailStatus("Error: " + err.message, "c-danger");
                done("Error: " + err.message);
            });
    }

    // -- View lifecycle --

    function onShow() {
        refreshLists();
        // D-123: the no-data boxes of the selected profile, else the active one.
        loadLimiterBoxes(currentDetail && currentDetail.kind === "profiles" ? currentDetail.name : null);
    }

    function init() {
        bindEvents();
    }

    PiAudio.registerGlobalConsumer("speaker-config", {
        init: init
    });

    document.addEventListener("DOMContentLoaded", function () {
        setTimeout(function () {
            var tabs = document.querySelectorAll('.nav-tab[data-view="config"]');
            for (var i = 0; i < tabs.length; i++) {
                tabs[i].addEventListener("click", function () {
                    setTimeout(onShow, 50);
                });
            }
            var cfgView = document.getElementById("view-config");
            if (cfgView && cfgView.classList.contains("active")) {
                onShow();
            }
        }, 0);
    });

})();
