//! Per-speaker limiter gate guard (AE design r4 6edb243d on r2 5ed405ab §4).
//!
//! GM refuses to open the gate unless every limiter instance named in the
//! ceilings record (configs/pipewire/limiter-record.json, written by
//! limiter_ceilings.py, the same function that writes the conf) is present in
//! the running convolver and reads back the recorded settings:
//! - a missing instance (no `<instance>:th` param on the convolver node):
//!   "limiter missing" (AE indicator fact S2);
//! - `th` differs from the record by more than 0.01 dB, or a pinned setting
//!   (ovs, lk, at, rt, mode, knee, boost, alr, g_in, g_out, dith, and since
//!   F-607 enabled, extsc and scp) differs:
//!   "limiter mismatch" (S3).
//! Since F-348 the open_gate order lives in open_guard.rs: the limiters boot
//! at the lowest shipped ceiling and GM writes the loaded generation's th,
//! clamps and delays (replacing r4's "GM never writes th"); this module keeps
//! the record parser, `status_json` and the r4 checks below. The check runs once per open_gate request,
//! on the convolver node's Props params (the same `pw-dump` source as the
//! gain integrity check).
//!
//! After F-581 (Architect d5131c54), the filters:
//! - G1: the loaded coefficient generation g<N> (PipeWire's start marker) IS
//!   the record of the filters. Refused if loaded != current ("filters
//!   changed, restart needed") or if a speaker WAV of g<N> no longer matches
//!   g<N>/SHA256SUMS.
//! - G2: every speaker channel's f_max in g<N>/meta.json must be <= the f_max
//!   the conf's th was computed from (the record's slots); else "these filters
//!   need a limiter update (rebuild)". No runtime threshold writes.
//! Not here: the venue-profile match (venues name no speaker profile today).

use std::collections::BTreeMap;

/// dB tolerance for the `th` readback (r2 §4).
pub const TH_TOLERANCE_DB: f64 = 0.01;
/// Absolute tolerance for the pinned settings (floats from enum/int ports).
const PINNED_TOLERANCE: f64 = 1e-6;

/// The recorded settings per limiter instance (numeric controls only).
#[derive(Debug, Clone, PartialEq)]
pub struct LimiterRecord {
    pub profile: String,
    pub instances: BTreeMap<String, BTreeMap<String, f64>>,
    /// Speaker slot file -> the f_max (Hz) its th was computed from; None =
    /// the slot carried an all-zero FIR (nothing passes).
    pub f_max_hz: BTreeMap<String, Option<f64>>,
    /// Speaker slot file -> its node, ceiling and limit source (UX r2
    /// b8717e63 indicators: per-channel ceilings, "fail-safe" = 5b).
    pub slots: BTreeMap<String, SlotInfo>,
    /// `clamp_<node>` -> its level (linear).
    pub backstop: BTreeMap<String, f64>,
    /// Speaker slot file -> the sha256 of the FIR the th was computed from.
    pub fir_sha256: BTreeMap<String, String>,
    /// F-348 add-3 (the shipped record only): node -> its caps.
    pub caps: BTreeMap<String, Caps>,
    /// F-348 add-3: "amp_chain" | "shipped_speakers" (the shipped record only).
    pub cap_source: Option<String>,
    /// F-348 C5 (the shipped record only): `delay_<node>` -> its numeric
    /// settings (max_delay_s, boot "Delay (s)", pinned Feedback/Feedforward).
    pub delays: BTreeMap<String, BTreeMap<String, f64>>,
}

/// F-348 add-3: one speaker channel's caps in the shipped record (linear).
#[derive(Debug, Clone, Copy, PartialEq)]
pub struct Caps {
    pub amp_clip_cap: f64,
    pub shipped_ceiling: f64,
}

/// One speaker slot of the record (`slots.<file>`).
#[derive(Debug, Clone, PartialEq, serde::Serialize)]
pub struct SlotInfo {
    pub node: String,
    pub dbfs: Option<f64>,
    pub limit: String,
    /// The backstop clamp level `clamp_<node>` (linear; limiter th + 0.5 dB).
    pub backstop: Option<f64>,
}

/// The speaker slot files of a coefficient generation (F-581).
pub const SPEAKER_SLOTS: [&str; 4] = [
    "combined_left_hp.wav", "combined_right_hp.wav", "combined_sub1_lp.wav", "combined_sub2_lp.wav",
];
/// F-627: a record that names the limiter instances from before the
/// per-speaker limiters (limiter_mains, limiter_sub1, limiter_sub2) is refused
/// with this text alone: the fix is one click (publish the filters again).
pub const PRE_F627_RECORD: &str =
    "these filters were published before the per-speaker limiters; publish them again";
const PRE_F627_INSTANCES: [&str; 3] = ["limiter_mains", "limiter_sub1", "limiter_sub2"];

/// f_max comparison slack (Hz): the same function on the same bin grid.
const F_MAX_SLACK_HZ: f64 = 0.5;

impl LimiterRecord {
    /// Parse the record JSON. Every instance must carry a positive `th`.
    pub fn parse(json: &str) -> Result<Self, String> {
        let v: serde_json::Value =
            serde_json::from_str(json).map_err(|e| format!("limiter record: {}", e))?;
        let profile = v
            .get("profile")
            .and_then(|p| p.as_str())
            .unwrap_or("")
            .to_string();
        let inst = v
            .get("instances")
            .and_then(|i| i.as_object())
            .ok_or_else(|| "limiter record: no instances".to_string())?;
        if inst.is_empty() {
            return Err("limiter record: no instances".to_string());
        }
        if PRE_F627_INSTANCES.iter().any(|n| inst.contains_key(*n)) {
            return Err(PRE_F627_RECORD.to_string());
        }
        let mut instances = BTreeMap::new();
        for (name, ctl) in inst {
            let obj = ctl
                .as_object()
                .ok_or_else(|| format!("limiter record: {} is not an object", name))?;
            let mut m = BTreeMap::new();
            for (k, val) in obj {
                if let Some(f) = val.as_f64() {
                    m.insert(k.clone(), f);
                }
            }
            match m.get("th") {
                Some(th) if *th > 0.0 => {}
                _ => return Err(format!("limiter record: {} has no positive th", name)),
            }
            instances.insert(name.clone(), m);
        }
        let mut f_max_hz = BTreeMap::new();
        let mut slot_info = BTreeMap::new();
        if let Some(slots) = v.get("slots").and_then(|s| s.as_object()) {
            for (name, e) in slots {
                f_max_hz.insert(name.clone(), e.get("f_max_hz").and_then(|f| f.as_f64()));
                let text = |k: &str| e.get(k).and_then(|x| x.as_str()).unwrap_or("").to_string();
                slot_info.insert(name.clone(), SlotInfo {
                    node: text("node"),
                    dbfs: e.get("dbfs").and_then(|x| x.as_f64()),
                    limit: text("limit"),
                    backstop: None,
                });
            }
        }
        let mut backstop = BTreeMap::new();
        if let Some(b) = v.get("backstop").and_then(|b| b.as_object()) {
            for s in slot_info.values_mut() {
                s.backstop = b.get(&format!("clamp_{}", s.node)).and_then(|x| x.as_f64());
            }
            for (k, x) in b {
                if let Some(f) = x.as_f64() {
                    backstop.insert(k.clone(), f);
                }
            }
        }
        let fir_sha256 = v
            .get("fir_sha256")
            .and_then(|f| f.as_object())
            .map(|m| m.iter().filter_map(|(k, x)| x.as_str().map(|s| (k.clone(), s.to_string()))).collect())
            .unwrap_or_default();
        let mut caps = BTreeMap::new();
        if let Some(c) = v.get("caps").and_then(|c| c.as_object()) {
            for (node, e) in c {
                let num = |k: &str| e.get(k).and_then(|x| x.as_f64()).filter(|x| *x > 0.0);
                match (num("amp_clip_cap"), num("shipped_ceiling")) {
                    (Some(a), Some(b)) => {
                        caps.insert(node.clone(), Caps { amp_clip_cap: a, shipped_ceiling: b });
                    }
                    _ => return Err(format!("limiter record: caps.{} needs positive amp_clip_cap and shipped_ceiling", node)),
                }
            }
        }
        let cap_source = v.get("cap_source").and_then(|c| c.as_str()).map(|s| s.to_string());
        let mut delays = BTreeMap::new();
        if let Some(d) = v.get("delays").and_then(|d| d.as_object()) {
            for (node, e) in d {
                let m: BTreeMap<String, f64> = e
                    .as_object()
                    .map(|o| o.iter().filter_map(|(k, x)| x.as_f64().map(|f| (k.clone(), f))).collect())
                    .unwrap_or_default();
                delays.insert(node.clone(), m);
            }
        }
        Ok(LimiterRecord { profile, instances, f_max_hz, slots: slot_info, backstop, fir_sha256, caps, cap_source, delays })
    }

    pub fn load(path: &str) -> Result<Self, String> {
        let text = std::fs::read_to_string(path)
            .map_err(|e| format!("limiter record {}: {}", path, e))?;
        Self::parse(&text)
    }
}

/// Check the convolver's params (`"<node>:<port>" -> value`) against the record.
/// Returns the FIRST problem as the refusal reason.
pub fn check(record: &LimiterRecord, params: &[(String, f64)]) -> Result<(), String> {
    let read: BTreeMap<&str, f64> = params.iter().map(|(k, v)| (k.as_str(), *v)).collect();
    for (inst, ctl) in &record.instances {
        let th_key = format!("{}:th", inst);
        let th = match read.get(th_key.as_str()) {
            Some(v) => *v,
            None => return Err(format!("limiter missing: {} (not in the running convolver)", inst)),
        };
        let want = ctl["th"];
        if th <= 0.0 {
            return Err(format!("limiter mismatch: {} th {} (record {})", inst, th, want));
        }
        let diff_db = 20.0 * (th / want).log10();
        if diff_db.abs() > TH_TOLERANCE_DB {
            return Err(format!(
                "limiter mismatch: {} th {:.6} vs record {:.6} ({:+.3} dB)",
                inst, th, want, diff_db
            ));
        }
        for (k, want) in ctl {
            if k == "th" {
                continue;
            }
            let key = format!("{}:{}", inst, k);
            match read.get(key.as_str()) {
                Some(v) if (v - want).abs() <= PINNED_TOLERANCE => {}
                Some(v) => {
                    return Err(format!("limiter mismatch: {} {} {} vs record {}", inst, k, v, want))
                }
                None => return Err(format!("limiter mismatch: {} {} not readable", inst, k)),
            }
        }
    }
    Ok(())
}

/// The limiter status for get_state (UX r2 b8717e63 indicators): the record
/// facts plus the last guard result. `last` = None: not checked yet.
pub fn status_json(
    record: &Option<Result<LimiterRecord, String>>,
    last: &Option<Result<(), String>>,
) -> serde_json::Value {
    use serde_json::json;
    let rec = match record {
        None => return json!({"record": "none"}),
        Some(Err(e)) => return json!({"record": "unreadable", "reason": e}),
        Some(Ok(r)) => r,
    };
    let channels: BTreeMap<&str, &SlotInfo> =
        rec.slots.values().map(|s| (s.node.as_str(), s)).collect();
    let (checked, ok, reason) = match last {
        None => (false, serde_json::Value::Null, serde_json::Value::Null),
        Some(Ok(())) => (true, json!(true), serde_json::Value::Null),
        Some(Err(e)) => (true, json!(false), json!(e)),
    };
    json!({
        "record": "ok",
        "profile": rec.profile,
        "checked": checked,
        "ok": ok,
        "reason": reason,
        // Owner rule #99: no fail-safe ceiling exists any more; a slot without
        // its own speaker + amp data is silent (D-123 shows it).
        "failsafe": false,
        "silent": rec.slots.values().filter(|s| s.limit == "no-data" || s.limit == "no-speaker")
            .map(|s| s.node.clone()).collect::<Vec<_>>(),
        "channels": channels,
    })
}

fn generation_name(s: &str) -> Option<String> {
    let name = s.trim().trim_end_matches('/').rsplit('/').next()?.to_string();
    let digits = name.strip_prefix('g')?;
    (!digits.is_empty() && digits.chars().all(|c| c.is_ascii_digit()) && !digits.starts_with('0'))
        .then_some(name)
}

fn sha256_file(path: &std::path::Path) -> Result<String, String> {
    use sha2::{Digest, Sha256};
    let data = std::fs::read(path).map_err(|e| format!("{}: {}", path.display(), e))?;
    Ok(Sha256::digest(&data).iter().map(|b| format!("{:02x}", b)).collect())
}

/// G1 + G2 on the coefficient store (`dir` = /var/lib/mugge/coeffs) with the
/// generation PipeWire loaded (`loaded_marker`). Returns the first problem.
pub fn check_filters(record: &LimiterRecord, dir: &std::path::Path, loaded_marker: &std::path::Path)
    -> Result<(), String>
{
    let loaded = std::fs::read_to_string(loaded_marker)
        .ok()
        .and_then(|s| generation_name(&s))
        .ok_or_else(|| "filters: the generation PipeWire loaded is unknown (restart needed)".to_string())?;
    let current = std::fs::read_link(dir.join("current"))
        .ok()
        .and_then(|p| generation_name(&p.to_string_lossy()))
        .ok_or_else(|| "filters: no current coefficient generation".to_string())?;
    if current != loaded {
        return Err(format!("filters changed, restart needed (loaded {}, current {})", loaded, current));
    }
    let gen = dir.join(&loaded);
    let sums_text = std::fs::read_to_string(gen.join("SHA256SUMS"))
        .map_err(|e| format!("filters: {}/SHA256SUMS: {}", loaded, e))?;
    let sums: BTreeMap<&str, &str> = sums_text
        .lines()
        .filter_map(|l| l.split_once("  ").map(|(h, n)| (n.trim(), h.trim())))
        .collect();
    for slot in SPEAKER_SLOTS {
        let want = sums.get(slot).ok_or_else(|| format!("filters: {}/SHA256SUMS lacks {}", loaded, slot))?;
        if sha256_file(&gen.join(slot))? != *want {
            return Err(format!("loaded filters do not match their checksums: {}/{}", loaded, slot));
        }
    }
    let meta: serde_json::Value = std::fs::read_to_string(gen.join("meta.json"))
        .ok()
        .and_then(|t| serde_json::from_str(&t).ok())
        .ok_or_else(|| format!("filters: {}/meta.json unreadable", loaded))?;
    for slot in SPEAKER_SLOTS {
        let built = record.f_max_hz.get(slot).copied().flatten();
        let entry = meta.get("f_max_hz").and_then(|m| m.get(slot));
        let loaded_fmax = match entry {
            None => return Err(format!(
                "these filters need a limiter update (rebuild): {}/{} has no f_max", loaded, slot)),
            Some(v) => v.as_f64(),
        };
        let ok = match (loaded_fmax, built) {
            (None, _) => true,                      // all-zero: nothing passes
            (Some(_), None) => false,               // the conf was built for silence here
            (Some(l), Some(b)) => l <= b + F_MAX_SLACK_HZ,
        };
        if !ok {
            return Err(format!(
                "these filters need a limiter update (rebuild): {} f_max {:?} Hz > built {:?} Hz",
                slot, loaded_fmax, built));
        }
    }
    Ok(())
}

/// All numeric `"<node>:<port>"` params of the convolver node in a pw-dump.
pub fn parse_pw_dump_params(json_str: &str) -> Result<Vec<(String, f64)>, String> {
    use crate::watchdog::CONVOLVER_NODE_NAME;
    let objects: serde_json::Value =
        serde_json::from_str(json_str).map_err(|e| format!("JSON parse error: {}", e))?;
    let array = objects
        .as_array()
        .ok_or_else(|| "pw-dump output is not a JSON array".to_string())?;
    let info = array.iter().find_map(|obj| {
        if obj.get("type").and_then(|t| t.as_str()) != Some("PipeWire:Interface:Node") {
            return None;
        }
        let info = obj.get("info")?;
        let name = info.get("props")?.get("node.name")?.as_str()?;
        (name == CONVOLVER_NODE_NAME).then_some(info)
    });
    let info = match info {
        Some(i) => i,
        None => return Err("convolver node not in pw-dump".to_string()),
    };
    let mut out = Vec::new();
    let props = info.get("params").and_then(|p| p.get("Props")).and_then(|p| p.as_array());
    for prop in props.into_iter().flatten() {
        let flat = match prop.get("params").and_then(|p| p.as_array()) {
            Some(a) => a,
            None => continue,
        };
        let mut it = flat.iter();
        while let (Some(k), Some(v)) = (it.next(), it.next()) {
            if let (Some(k), Some(f)) = (k.as_str(), v.as_f64()) {
                out.push((k.to_string(), f));
            }
        }
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    const RECORD: &str = r#"{
      "profile": "2way-200hz-markaudio-ultimax",
      "instances": {
        "limiter_left_hp": {"plugin": "http://lsp-plug.in/plugins/lv2/limiter_mono",
                          "th": 0.020303, "lk": 2.0, "at": 2.0, "rt": 20.0, "mode": 1, "boost": 0, "alr": 0},
        "limiter_sub1_lp": {"plugin": "x", "th": 0.171592, "lk": 2.0, "mode": 1, "boost": 0, "alr": 0}
      }
    }"#;

    fn good() -> Vec<(String, f64)> {
        let mut v = vec![("gain_left_hp:Mult".to_string(), 0.0)];
        for (k, x) in [("th", 0.020303), ("lk", 2.0), ("at", 2.0), ("rt", 20.0), ("mode", 1.0),
                       ("boost", 0.0), ("alr", 0.0)] {
            v.push((format!("limiter_left_hp:{}", k), x));
        }
        for (k, x) in [("th", 0.171592), ("lk", 2.0), ("mode", 1.0), ("boost", 0.0), ("alr", 0.0)] {
            v.push((format!("limiter_sub1_lp:{}", k), x));
        }
        v
    }

    fn with(mut v: Vec<(String, f64)>, key: &str, val: f64) -> Vec<(String, f64)> {
        for p in v.iter_mut() {
            if p.0 == key {
                p.1 = val;
            }
        }
        v
    }

    #[test]
    fn record_parses_numeric_controls_only() {
        let r = LimiterRecord::parse(RECORD).unwrap();
        assert_eq!(r.profile, "2way-200hz-markaudio-ultimax");
        assert_eq!(r.instances.len(), 2);
        assert!(!r.instances["limiter_left_hp"].contains_key("plugin"));
        assert_eq!(r.instances["limiter_sub1_lp"]["th"], 0.171592);
    }

    #[test]
    fn record_without_th_or_instances_is_refused() {
        assert!(LimiterRecord::parse(r#"{"instances": {}}"#).is_err());
        assert!(LimiterRecord::parse(r#"{"instances": {"a": {"lk": 2}}}"#).is_err());
        assert!(LimiterRecord::parse(r#"{"instances": {"a": {"th": 0}}}"#).is_err());
        assert!(LimiterRecord::parse("not json").is_err());
    }

    #[test]
    fn matching_readback_passes() {
        let r = LimiterRecord::parse(RECORD).unwrap();
        assert_eq!(check(&r, &good()), Ok(()));
        // within 0.01 dB
        let v = with(good(), "limiter_sub1_lp:th", 0.171592 * 1.0005);
        assert_eq!(check(&r, &v), Ok(()));
    }

    #[test]
    fn missing_instance_is_refused() {
        let r = LimiterRecord::parse(RECORD).unwrap();
        let v: Vec<_> = good().into_iter().filter(|(k, _)| !k.starts_with("limiter_sub1_lp:")).collect();
        let e = check(&r, &v).unwrap_err();
        assert!(e.starts_with("limiter missing: limiter_sub1_lp"), "{}", e);
    }

    #[test]
    fn th_off_by_more_than_0_01_db_is_refused() {
        let r = LimiterRecord::parse(RECORD).unwrap();
        let v = with(good(), "limiter_left_hp:th", 0.020303 * 1.002); // +0.017 dB
        let e = check(&r, &v).unwrap_err();
        assert!(e.starts_with("limiter mismatch: limiter_left_hp th"), "{}", e);
        let v = with(good(), "limiter_left_hp:th", 1.0); // LSP default
        assert!(check(&r, &v).is_err());
    }

    #[test]
    fn status_json_carries_record_facts_and_the_last_check() {
        let shipped = include_str!("../tests/fixtures/limiter-record.json");
        let rec = Some(LimiterRecord::parse(shipped));
        let v = status_json(&rec, &None);
        assert_eq!(v["record"], "ok");
        assert_eq!(v["checked"], false);
        assert_eq!(v["failsafe"], false);
        assert_eq!(v["channels"]["left_hp"]["dbfs"], -33.85);
        assert_eq!(v["channels"]["sub1_lp"]["dbfs"], -14.87);
        assert_eq!(v["channels"]["sub2_lp"]["limit"], "no-speaker");
        assert_eq!(v["silent"], serde_json::json!(["sub2_lp"]));
        assert_eq!(v["channels"]["right_hp"]["backstop"], 0.0215061);
        let v = status_json(&rec, &Some(Err("limiter missing: limiter_sub1_lp (x)".into())));
        assert_eq!((v["checked"].clone(), v["ok"].clone()), (serde_json::json!(true), serde_json::json!(false)));
        assert_eq!(v["reason"], "limiter missing: limiter_sub1_lp (x)");
        assert_eq!(status_json(&rec, &Some(Ok(())))["ok"], true);
        assert_eq!(status_json(&None, &None)["record"], "none");
        assert_eq!(status_json(&Some(Err("bad".into())), &None)["record"], "unreadable");
        assert_eq!(status_json(&rec, &None)["failsafe"], false);
    }

    /// tests/fixtures/limiter-record.json is a byte-identical copy of the
    /// shipped configs/pipewire/limiter-record.json (the GM Nix source has
    /// no configs/): limiter_ceilings.py --write writes both, and its
    /// --check (test_shipped_conf_and_record_are_current) fails if they differ.
    ///
    /// F-607: the SHIPPED record pins enabled, extsc and scp (all 4
    /// instances, F-627: one mono limiter per speaker, no slink), so a
    /// bypassed limiter is refused.
    #[test]
    fn shipped_record_pins_enabled_extsc_scp() {
        let r = LimiterRecord::parse(include_str!("../tests/fixtures/limiter-record.json"))
            .unwrap();
        let names: Vec<&str> = r.instances.keys().map(|k| k.as_str()).collect();
        assert_eq!(names, ["limiter_left_hp", "limiter_right_hp", "limiter_sub1_lp", "limiter_sub2_lp"]);
        for inst in &names {
            let c = &r.instances[*inst];
            assert_eq!((c["enabled"], c["extsc"], c["scp"]), (1.0, 0.0, 1.0), "{}", inst);
            assert!(!c.contains_key("slink"), "{}", inst);
            // F-627: the same latency settings on all 4 (L/R stay aligned).
            for k in ["lk", "ovs", "mode", "at", "rt"] {
                assert_eq!(c[k], r.instances["limiter_left_hp"][k], "{} {}", inst, k);
            }
        }
        // The running graph as recorded passes; each of the 4 changed is refused.
        let live: Vec<(String, f64)> = r
            .instances
            .iter()
            .flat_map(|(i, c)| c.iter().map(move |(k, v)| (format!("{}:{}", i, k), *v)))
            .collect();
        assert_eq!(check(&r, &live), Ok(()));
        let e = check(&r, &with(live.clone(), "limiter_sub1_lp:enabled", 0.0)).unwrap_err();
        assert_eq!(e, "limiter mismatch: limiter_sub1_lp enabled 0 vs record 1");
        for (key, bad) in [("limiter_right_hp:extsc", 1.0), ("limiter_sub2_lp:scp", 0.5),
                           ("limiter_left_hp:scp", 0.0)] {
            let e = check(&r, &with(live.clone(), key, bad)).unwrap_err();
            assert!(e.starts_with("limiter mismatch: "), "{}: {}", key, e);
        }
        let no_enabled: Vec<_> = live.into_iter().filter(|(k, _)| k != "limiter_left_hp:enabled").collect();
        assert!(check(&r, &no_enabled).unwrap_err().contains("enabled not readable"));
    }

    #[test]
    fn pre_f627_record_is_refused_with_the_plain_text() {
        for old in ["limiter_mains", "limiter_sub1", "limiter_sub2"] {
            let json = format!(r#"{{"instances": {{"{}": {{"th": 0.02}}}}}}"#, old);
            assert_eq!(LimiterRecord::parse(&json).unwrap_err(), PRE_F627_RECORD);
        }
        assert_eq!(PRE_F627_RECORD,
                   "these filters were published before the per-speaker limiters; publish them again");
    }

    #[test]
    fn pinned_setting_differs_is_refused() {
        let r = LimiterRecord::parse(RECORD).unwrap();
        let v = with(good(), "limiter_left_hp:boost", 1.0); // the LSP default
        let e = check(&r, &v).unwrap_err();
        assert_eq!(e, "limiter mismatch: limiter_left_hp boost 1 vs record 0");
        let v: Vec<_> = good().into_iter().filter(|(k, _)| k != "limiter_sub1_lp:alr").collect();
        assert!(check(&r, &v).unwrap_err().contains("alr not readable"));
    }

    fn store(fmax_sub1: serde_json::Value) -> (std::path::PathBuf, std::path::PathBuf, LimiterRecord) {
        use sha2::{Digest, Sha256};
        // A counter, not only the clock: parallel tests got the same name
        // (macOS clock resolution), so one test's symlink() hit the other's.
        static N: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
        let base = std::env::temp_dir().join(format!("gm-lim-{}-{}-{}", std::process::id(),
            N.fetch_add(1, std::sync::atomic::Ordering::Relaxed),
            std::time::SystemTime::now().duration_since(std::time::UNIX_EPOCH).unwrap().as_nanos()));
        let g = base.join("g2");
        std::fs::create_dir_all(&g).unwrap();
        let mut sums = String::new();
        for (i, s) in SPEAKER_SLOTS.iter().enumerate() {
            let data = vec![i as u8; 64];
            std::fs::write(g.join(s), &data).unwrap();
            let h: String = Sha256::digest(&data).iter().map(|b| format!("{:02x}", b)).collect();
            sums.push_str(&format!("{}  {}\n", h, s));
        }
        std::fs::write(g.join("SHA256SUMS"), sums).unwrap();
        let meta = serde_json::json!({"f_max_hz": {
            "combined_left_hp.wav": 24000.0, "combined_right_hp.wav": 24000.0,
            "combined_sub1_lp.wav": fmax_sub1, "combined_sub2_lp.wav": null}});
        std::fs::write(g.join("meta.json"), meta.to_string()).unwrap();
        std::os::unix::fs::symlink("g2", base.join("current")).unwrap();
        let marker = base.join("loaded");
        std::fs::write(&marker, "g2\n").unwrap();
        let rec = LimiterRecord::parse(r#"{"instances": {"limiter_sub1_lp": {"th": 0.18}},
            "slots": {"combined_left_hp.wav": {"f_max_hz": 24000.0}, "combined_right_hp.wav": {"f_max_hz": 24000.0},
                      "combined_sub1_lp.wav": {"f_max_hz": 1122.1}, "combined_sub2_lp.wav": {"f_max_hz": null}}}"#).unwrap();
        (base, marker, rec)
    }

    #[test]
    fn filters_intact_and_within_f_max_pass() {
        let (base, marker, rec) = store(serde_json::json!(1122.1));
        assert_eq!(check_filters(&rec, &base, &marker), Ok(()));
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn filters_changed_without_restart_is_refused() {
        let (base, marker, rec) = store(serde_json::json!(1122.1));
        std::fs::write(&marker, "g1\n").unwrap();
        let e = check_filters(&rec, &base, &marker).unwrap_err();
        assert!(e.starts_with("filters changed, restart needed"), "{}", e);
        std::fs::remove_file(&marker).unwrap();
        assert!(check_filters(&rec, &base, &marker).unwrap_err().contains("unknown"));
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn tampered_wav_is_refused() {
        let (base, marker, rec) = store(serde_json::json!(1122.1));
        std::fs::write(base.join("g2").join("combined_sub1_lp.wav"), b"other").unwrap();
        let e = check_filters(&rec, &base, &marker).unwrap_err();
        assert_eq!(e, "loaded filters do not match their checksums: g2/combined_sub1_lp.wav");
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn wider_band_filter_needs_a_limiter_rebuild() {
        let (base, marker, rec) = store(serde_json::json!(5000.0));
        let e = check_filters(&rec, &base, &marker).unwrap_err();
        assert!(e.starts_with("these filters need a limiter update (rebuild)"), "{}", e);
        let (base2, marker2, rec2) = store(serde_json::Value::Null);   // all-zero sub1: fine
        assert_eq!(check_filters(&rec2, &base2, &marker2), Ok(()));
        let _ = std::fs::remove_dir_all(&base);
        let _ = std::fs::remove_dir_all(&base2);
    }

    #[test]
    fn pw_dump_params_from_the_convolver_node() {
        let dump = r#"[
          {"type": "PipeWire:Interface:Node", "info": {"props": {"node.name": "other"},
            "params": {"Props": [{"params": ["limiter_left_hp:th", 9.0]}]}}},
          {"type": "PipeWire:Interface:Node", "info": {"props": {"node.name": "pi4audio-convolver"},
            "params": {"Props": [{"volume": 1.0}, {"params": ["gain_left_hp:Mult", 0.0,
              "limiter_left_hp:th", 0.020303, "limiter_left_hp:mode", 1, "bogus", "x"]}]}}}
        ]"#;
        let p = parse_pw_dump_params(dump).unwrap();
        assert_eq!(p, vec![
            ("gain_left_hp:Mult".to_string(), 0.0),
            ("limiter_left_hp:th".to_string(), 0.020303),
            ("limiter_left_hp:mode".to_string(), 1.0),
        ]);
        assert!(parse_pw_dump_params("[]").is_err());
    }
}
