//! Per-speaker limiter gate guard (AE design r4 6edb243d on r2 5ed405ab §4).
//!
//! GM refuses to open the gate unless every limiter instance named in the
//! ceilings record (configs/pipewire/limiter-record.json, written by
//! limiter_ceilings.py, the same function that writes the conf) is present in
//! the running convolver and reads back the recorded settings:
//! - a missing instance (no `<instance>:th` param on the convolver node):
//!   "limiter missing" (AE indicator fact S2);
//! - `th` differs from the record by more than 0.01 dB, or a pinned setting
//!   (ovs, lk, at, rt, mode, knee, boost, alr, g_in, g_out, dith) differs:
//!   "limiter mismatch" (S3).
//! GM never writes `th` (r2 §4). The check runs once per open_gate request,
//! on the convolver node's Props params (the same `pw-dump` source as the
//! gain integrity check).
//!
//! Not here yet: the record's FIR checksums vs the filters PipeWire loaded
//! (the F-581 fold-in is an Architect design point), and the venue-profile
//! match (venues name no speaker profile today).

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
}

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
        Ok(LimiterRecord { profile, instances })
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
        "limiter_mains": {"plugin": "http://lsp-plug.in/plugins/lv2/limiter_stereo",
                          "th": 0.020303, "lk": 2.0, "at": 2.0, "rt": 20.0, "mode": 1, "boost": 0, "alr": 0},
        "limiter_sub1": {"plugin": "x", "th": 0.171592, "lk": 2.0, "mode": 1, "boost": 0, "alr": 0}
      }
    }"#;

    fn good() -> Vec<(String, f64)> {
        let mut v = vec![("gain_left_hp:Mult".to_string(), 0.0)];
        for (k, x) in [("th", 0.020303), ("lk", 2.0), ("at", 2.0), ("rt", 20.0), ("mode", 1.0),
                       ("boost", 0.0), ("alr", 0.0)] {
            v.push((format!("limiter_mains:{}", k), x));
        }
        for (k, x) in [("th", 0.171592), ("lk", 2.0), ("mode", 1.0), ("boost", 0.0), ("alr", 0.0)] {
            v.push((format!("limiter_sub1:{}", k), x));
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
        assert!(!r.instances["limiter_mains"].contains_key("plugin"));
        assert_eq!(r.instances["limiter_sub1"]["th"], 0.171592);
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
        let v = with(good(), "limiter_sub1:th", 0.171592 * 1.0005);
        assert_eq!(check(&r, &v), Ok(()));
    }

    #[test]
    fn missing_instance_is_refused() {
        let r = LimiterRecord::parse(RECORD).unwrap();
        let v: Vec<_> = good().into_iter().filter(|(k, _)| !k.starts_with("limiter_sub1:")).collect();
        let e = check(&r, &v).unwrap_err();
        assert!(e.starts_with("limiter missing: limiter_sub1"), "{}", e);
    }

    #[test]
    fn th_off_by_more_than_0_01_db_is_refused() {
        let r = LimiterRecord::parse(RECORD).unwrap();
        let v = with(good(), "limiter_mains:th", 0.020303 * 1.002); // +0.017 dB
        let e = check(&r, &v).unwrap_err();
        assert!(e.starts_with("limiter mismatch: limiter_mains th"), "{}", e);
        let v = with(good(), "limiter_mains:th", 1.0); // LSP default
        assert!(check(&r, &v).is_err());
    }

    #[test]
    fn pinned_setting_differs_is_refused() {
        let r = LimiterRecord::parse(RECORD).unwrap();
        let v = with(good(), "limiter_mains:boost", 1.0); // the LSP default
        let e = check(&r, &v).unwrap_err();
        assert_eq!(e, "limiter mismatch: limiter_mains boost 1 vs record 0");
        let v: Vec<_> = good().into_iter().filter(|(k, _)| k != "limiter_sub1:alr").collect();
        assert!(check(&r, &v).unwrap_err().contains("alr not readable"));
    }

    #[test]
    fn pw_dump_params_from_the_convolver_node() {
        let dump = r#"[
          {"type": "PipeWire:Interface:Node", "info": {"props": {"node.name": "other"},
            "params": {"Props": [{"params": ["limiter_mains:th", 9.0]}]}}},
          {"type": "PipeWire:Interface:Node", "info": {"props": {"node.name": "pi4audio-convolver"},
            "params": {"Props": [{"volume": 1.0}, {"params": ["gain_left_hp:Mult", 0.0,
              "limiter_mains:th", 0.020303, "limiter_mains:mode", 1, "bogus", "x"]}]}}}
        ]"#;
        let p = parse_pw_dump_params(dump).unwrap();
        assert_eq!(p, vec![
            ("gain_left_hp:Mult".to_string(), 0.0),
            ("limiter_mains:th".to_string(), 0.020303),
            ("limiter_mains:mode".to_string(), 1.0),
        ]);
        assert!(parse_pw_dump_params("[]").is_err());
    }
}
