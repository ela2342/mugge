//! F-320 E: zero the gains at GM start, and on a closed gate (AE + Arch
//! ruling r3 8004d044, owner: "On crash, go silent").
//!
//! c1: GM's own state starts with the gate closed, but after a GM-only
//! restart the convolver may still carry the live gains of an open gate.
//! So when GM first sees the convolver after its own start it writes Mult 0
//! and Add 0 on all 8 `gain_*` builtins, reads them back, and only when all
//! 8 read 0 is the gate "closed". Until then it is "unknown" and open_gate
//! is refused; a failed read-back writes again and stays "unknown".
//!
//! c2: the 30-s check reads Mult != 0 or Add != 0 while the gate is closed
//! (closed when the read started and still closed): it writes 0 on all 8,
//! logs "closed-gate gain found", and the gate stays closed, "unknown"
//! until the read-back. GM never writes a non-zero value here.
//!
//! The write and the read-back are one tick apart, so the read sees the
//! applied values, not the ones before the write.

use crate::watchdog::{CONVOLVER_NODE_NAME, GAIN_PARAM_NAMES};

/// One `gain_*` builtin's values as read from the convolver's Props.
#[derive(Debug, Clone, PartialEq)]
pub struct GainLevel {
    pub name: String,
    pub mult: Option<f64>,
    pub add: Option<f64>,
}

/// True when EVERY discovered `gain_*` reads Mult and Add exactly 0 AND the
/// 8 known names are among them (F-348 add-2 9fad423c: a missing known name
/// is not closed; an unknown gain_*, e.g. gain_mid, counts like the others).
pub fn all_zero(levels: &[GainLevel]) -> bool {
    let known_present = GAIN_PARAM_NAMES.iter().all(|want| levels.iter().any(|l| l.name == *want));
    known_present && levels.iter().all(|l| l.mult == Some(0.0) && l.add == Some(0.0))
}

/// Names of the discovered `gain_*` builtins that read Mult != 0 or Add != 0.
pub fn nonzero(levels: &[GainLevel]) -> Vec<String> {
    levels
        .iter()
        .filter(|l| l.mult.map_or(false, |m| m != 0.0) || l.add.map_or(false, |a| a != 0.0))
        .map(|l| l.name.clone())
        .collect()
}

/// The gain stages to zero: the 8 known names first (written at once, the
/// fast safety path), then every other discovered gain_* in name order.
pub fn mute_names<'a>(discovered: impl IntoIterator<Item = &'a str>) -> Vec<String> {
    let mut out: Vec<String> = GAIN_PARAM_NAMES.iter().map(|n| n.to_string()).collect();
    let mut extra: Vec<String> = discovered
        .into_iter()
        .filter(|n| n.starts_with("gain_") && !GAIN_PARAM_NAMES.contains(n))
        .map(|n| n.to_string())
        .collect();
    extra.sort();
    extra.dedup();
    out.extend(extra);
    out
}

/// The operator's name for a gain builtin (UX: "<channel>").
pub fn channel_label(name: &str) -> &str {
    match name {
        "gain_left_hp" => "Left",
        "gain_right_hp" => "Right",
        "gain_sub1_lp" => "Sub 1",
        "gain_sub2_lp" => "Sub 2",
        "gain_hp_l" => "Headphone L",
        "gain_hp_r" => "Headphone R",
        "gain_iem_l" => "IEM L",
        "gain_iem_r" => "IEM R",
        other => other,
    }
}

/// c2 log detail: every non-zero control with its value.
pub fn nonzero_detail(levels: &[GainLevel]) -> String {
    let mut out = Vec::new();
    for l in levels.iter().filter(|l| GAIN_PARAM_NAMES.contains(&l.name.as_str())) {
        for (ctl, v) in [("Mult", l.mult), ("Add", l.add)] {
            if let Some(v) = v.filter(|v| *v != 0.0) {
                out.push(format!("{}:{} = {}", l.name, ctl, v));
            }
        }
    }
    out.join(", ")
}

/// Why GM last closed the gate on its own (F-320 E c2). `text` is the
/// display string (unchanged, AE / UX r2 b++); `code`, `channels` and
/// `at_ms` are the machine-readable form for the UI notice (F-609, Arch:
/// the UI never parses `text`). A new event has a new `at_ms`.
#[derive(Debug, Clone, PartialEq)]
pub struct CloseReason {
    pub text: String,
    pub code: &'static str,
    pub channels: Vec<String>,
    pub at_ms: u64,
}

/// The code of a c2 re-zero: a gain above 0 found while muted, set back to 0.
pub const REZERO_CODE: &str = "rezero";

/// c2: the full close reason for a re-zero, stamped with `at_ms`.
pub fn rezero_close_reason(levels: &[GainLevel], at_ms: u64) -> CloseReason {
    CloseReason {
        text: closed_gate_reason(levels),
        code: REZERO_CODE,
        channels: nonzero(levels).iter().map(|n| channel_label(n).to_string()).collect(),
        at_ms,
    }
}

/// c2 close reason (AE, UX r2 b++): shown in the existing gate state line.
pub fn closed_gate_reason(levels: &[GainLevel]) -> String {
    let bad = nonzero(levels);
    let names: Vec<&str> = bad.iter().map(|n| channel_label(n)).collect();
    format!("a gain was above 0 while muted; set back to 0 ({})", names.join(", "))
}

/// c2: act only when the gate was closed when the read started AND is
/// still closed, and some gain is not 0. An open gate is never touched.
pub fn closed_gate_gain_found(
    closed_at_read_start: bool,
    closed_now: bool,
    levels: &[GainLevel],
) -> bool {
    closed_at_read_start && closed_now && !nonzero(levels).is_empty()
}

#[derive(Debug, Clone, Copy, PartialEq)]
enum Phase {
    /// Not (or no longer) confirmed: write zeros when the convolver is seen.
    Unconfirmed,
    /// Zeros written; read back on the next tick.
    AwaitReadback,
    Confirmed,
}

/// What GM needs from the graph (a fake in the tests).
pub trait GainPort {
    fn convolver_present(&self) -> bool;
    /// Write Mult 0 and Add 0 on each of `names`; false if a write failed.
    fn write_zeros(&mut self, names: &[String]) -> bool;
    /// The convolver's gain values; Ok(None) when it is not in the graph.
    fn read_levels(&mut self) -> Result<Option<Vec<GainLevel>>, String>;
}

/// The outcome of one tick, for the log and the tests.
#[derive(Debug, Clone, PartialEq)]
pub enum Tick {
    Idle,
    Wrote,
    Confirmed,
    ReadbackFailed(String),
}

#[derive(Debug)]
pub struct GateZero {
    phase: Phase,
    attempts: u32,
}

impl Default for GateZero {
    fn default() -> Self {
        Self::new()
    }
}

impl GateZero {
    /// At GM start: not confirmed.
    pub fn new() -> Self {
        Self { phase: Phase::Unconfirmed, attempts: 0 }
    }

    /// The gate may be reported "closed"/"open" and opened only when true.
    pub fn confirmed(&self) -> bool {
        self.phase == Phase::Confirmed
    }

    /// c2: a closed-gate gain was found and zeros were written; the state
    /// is "unknown" until the next tick reads all 8 back at 0.
    pub fn zeros_written_after_finding(&mut self) {
        self.phase = Phase::AwaitReadback;
        self.attempts = 1;
    }

    /// One step: write zeros once the convolver is seen, then read back
    /// on the next tick; any failure writes again on the tick after.
    pub fn tick(&mut self, port: &mut impl GainPort) -> Tick {
        match self.phase {
            Phase::Confirmed => Tick::Idle,
            Phase::Unconfirmed => {
                if !port.convolver_present() {
                    return Tick::Idle;
                }
                // add-2: discover every gain_* first, then zero them all.
                let names = match port.read_levels() {
                    Ok(Some(levels)) => mute_names(levels.iter().map(|l| l.name.as_str())),
                    Ok(None) => return Tick::ReadbackFailed(
                        format!("{} not in the read", CONVOLVER_NODE_NAME)),
                    Err(e) => return Tick::ReadbackFailed(e),
                };
                self.attempts += 1;
                if !port.write_zeros(&names) {
                    return Tick::ReadbackFailed("a zero write failed".to_string());
                }
                self.phase = Phase::AwaitReadback;
                Tick::Wrote
            }
            Phase::AwaitReadback => {
                let verdict = match port.read_levels() {
                    Ok(Some(levels)) if all_zero(&levels) => Ok(()),
                    Ok(Some(levels)) => {
                        let bad = nonzero(&levels);
                        Err(if bad.is_empty() {
                            "not all 8 gains read back".to_string()
                        } else {
                            format!("not 0 on read-back: {}", bad.join(", "))
                        })
                    }
                    Ok(None) => Err(format!("{} not in the read", CONVOLVER_NODE_NAME)),
                    Err(e) => Err(e),
                };
                match verdict {
                    Ok(()) => {
                        self.phase = Phase::Confirmed;
                        Tick::Confirmed
                    }
                    Err(e) => {
                        self.phase = Phase::Unconfirmed;
                        Tick::ReadbackFailed(e)
                    }
                }
            }
        }
    }

    /// Zero writes until the current confirmation (for the log).
    pub fn attempts(&self) -> u32 {
        self.attempts
    }
}

/// Parse Mult and Add of the `gain_*` builtins from `pw-dump` JSON.
/// Ok(None) when the convolver node is not in the dump.
pub fn parse_pw_dump_levels(json_str: &str) -> Result<Option<Vec<GainLevel>>, String> {
    let objects: serde_json::Value =
        serde_json::from_str(json_str).map_err(|e| format!("JSON parse error: {}", e))?;
    let array = objects
        .as_array()
        .ok_or_else(|| "pw-dump output is not a JSON array".to_string())?;
    let info = array
        .iter()
        .filter(|o| o.get("type").and_then(|t| t.as_str()) == Some("PipeWire:Interface:Node"))
        .filter_map(|o| o.get("info"))
        .find(|info| {
            info.get("props")
                .and_then(|p| p.get("node.name"))
                .and_then(|n| n.as_str())
                == Some(CONVOLVER_NODE_NAME)
        });
    let info = match info {
        Some(i) => i,
        None => return Ok(None),
    };
    // add-2: every gain_* on the node, the union of all Props entries.
    let mut levels: Vec<GainLevel> = Vec::new();
    let props = info
        .get("params")
        .and_then(|p| p.get("Props"))
        .and_then(|p| p.as_array())
        .cloned()
        .unwrap_or_default();
    for obj in &props {
        let flat = match obj.get("params").and_then(|p| p.as_array()) {
            Some(a) => a,
            None => continue,
        };
        for pair in flat.chunks(2) {
            let (key, val) = match (pair.first().and_then(|k| k.as_str()), pair.get(1)) {
                (Some(k), Some(v)) => (k, v),
                _ => continue,
            };
            let (name, ctl) = match key.rsplit_once(':') {
                Some(x) => x,
                None => continue,
            };
            if !name.starts_with("gain_") {
                continue;
            }
            let i = match levels.iter().position(|l| l.name == name) {
                Some(i) => i,
                None => {
                    levels.push(GainLevel { name: name.to_string(), mult: None, add: None });
                    levels.len() - 1
                }
            };
            match ctl {
                "Mult" => levels[i].mult = val.as_f64(),
                "Add" => levels[i].add = val.as_f64(),
                _ => {}
            }
        }
    }
    Ok(Some(levels))
}

#[cfg(test)]
mod tests {
    use super::*;

    fn levels(mult: f64, add: f64) -> Vec<GainLevel> {
        GAIN_PARAM_NAMES
            .iter()
            .map(|n| GainLevel { name: n.to_string(), mult: Some(mult), add: Some(add) })
            .collect()
    }

    /// A fake convolver: writes land on the NEXT apply(), as PipeWire
    /// applies a Props change after the write returns.
    struct FakeGraph {
        present: bool,
        live: Vec<GainLevel>,
        pending: Option<Vec<GainLevel>>,
        writes: u32,
        fail_reads: u32,
        /// Something (e.g. a stale client) puts the gains back up once.
        bounce_back: Option<f64>,
    }

    impl FakeGraph {
        fn with_live(mult: f64) -> Self {
            Self { present: true, live: levels(mult, 0.0), pending: None, writes: 0,
                   fail_reads: 0, bounce_back: None }
        }
        fn apply(&mut self) {
            if let Some(p) = self.pending.take() {
                self.live = p;
            }
            if let Some(m) = self.bounce_back.take() {
                self.live = levels(m, 0.0);
            }
        }
    }

    impl GainPort for FakeGraph {
        fn convolver_present(&self) -> bool {
            self.present
        }
        fn write_zeros(&mut self, names: &[String]) -> bool {
            self.writes += 1;
            let mut next = self.live.clone();
            for l in next.iter_mut().filter(|l| names.contains(&l.name)) {
                l.mult = Some(0.0);
                l.add = Some(0.0);
            }
            self.pending = Some(next);
            true
        }
        fn read_levels(&mut self) -> Result<Option<Vec<GainLevel>>, String> {
            if self.fail_reads > 0 {
                self.fail_reads -= 1;
                return Err("pw-dump timeout".to_string());
            }
            Ok(if self.present { Some(self.live.clone()) } else { None })
        }
    }

    fn run(z: &mut GateZero, g: &mut FakeGraph) -> Tick {
        let t = z.tick(g);
        g.apply();
        t
    }

    // -- c1: startup ------------------------------------------------------

    #[test]
    fn c1_live_gains_after_gm_restart_are_zeroed_then_confirmed() {
        // GM restarted while the gate was open: the convolver still has the
        // venue gains. Unknown until the read-back shows all 8 at 0.
        let mut g = FakeGraph::with_live(0.0203);
        let mut z = GateZero::new();
        assert!(!z.confirmed());
        assert_eq!(run(&mut z, &mut g), Tick::Wrote);
        assert!(!z.confirmed(), "reported closed before the read-back");
        assert_eq!(run(&mut z, &mut g), Tick::Confirmed);
        assert!(z.confirmed());
        assert!(all_zero(&g.live));
        assert_eq!(run(&mut z, &mut g), Tick::Idle);
        assert_eq!(g.writes, 1);
    }

    #[test]
    fn c1_waits_for_the_convolver() {
        let mut g = FakeGraph::with_live(0.5);
        g.present = false;
        let mut z = GateZero::new();
        for _ in 0..3 {
            assert_eq!(run(&mut z, &mut g), Tick::Idle);
        }
        assert_eq!(g.writes, 0);
        assert!(!z.confirmed());
        g.present = true;
        assert_eq!(run(&mut z, &mut g), Tick::Wrote);
        assert_eq!(run(&mut z, &mut g), Tick::Confirmed);
    }

    #[test]
    fn c1_failed_reads_retry_and_stay_unknown() {
        // The discovery read fails twice: no write, still unknown.
        let mut g = FakeGraph::with_live(0.3);
        g.fail_reads = 2;
        let mut z = GateZero::new();
        assert!(matches!(run(&mut z, &mut g), Tick::ReadbackFailed(_)));
        assert!(matches!(run(&mut z, &mut g), Tick::ReadbackFailed(_)));
        assert_eq!(g.writes, 0);
        assert!(!z.confirmed());
        assert_eq!(run(&mut z, &mut g), Tick::Wrote);
        // The read-back fails once: write again, still unknown.
        g.fail_reads = 1;
        assert!(matches!(run(&mut z, &mut g), Tick::ReadbackFailed(_)));
        assert!(!z.confirmed());
        assert_eq!(run(&mut z, &mut g), Tick::Wrote);
        assert_eq!(run(&mut z, &mut g), Tick::Confirmed);
        assert_eq!(g.writes, 2);
    }

    // -- add-2: N-way gain stages ------------------------------------------

    fn with_mid(mid: f64) -> Vec<GainLevel> {
        let mut lv = levels(0.0203, 0.0);
        lv.push(GainLevel { name: "gain_mid".into(), mult: Some(mid), add: Some(0.0) });
        lv
    }

    #[test]
    fn c1_zeroes_an_unknown_gain_stage_too() {
        let mut g = FakeGraph::with_live(0.0);
        g.live = with_mid(0.02);
        let mut z = GateZero::new();
        assert_eq!(run(&mut z, &mut g), Tick::Wrote);
        assert_eq!(run(&mut z, &mut g), Tick::Confirmed);
        assert_eq!(g.live.len(), 9);
        assert!(g.live.iter().all(|l| l.mult == Some(0.0) && l.add == Some(0.0)), "{:?}", g.live);
    }

    #[test]
    fn closed_needs_every_discovered_stage_at_0() {
        let mut lv = levels(0.0, 0.0);
        lv.push(GainLevel { name: "gain_mid".into(), mult: Some(0.02), add: Some(0.0) });
        assert!(!all_zero(&lv), "a live gain_mid must not read closed");
        assert_eq!(nonzero(&lv), vec!["gain_mid".to_string()]);
        lv[8].mult = Some(0.0);
        assert!(all_zero(&lv));
    }

    #[test]
    fn c2_finds_an_unknown_stage_behind_a_closed_gate() {
        let mut lv = levels(0.0, 0.0);
        lv.push(GainLevel { name: "gain_hf_1".into(), mult: Some(0.0), add: Some(0.01) });
        assert!(closed_gate_gain_found(true, true, &lv));
        assert_eq!(closed_gate_reason(&lv),
                   "a gain was above 0 while muted; set back to 0 (gain_hf_1)");
    }

    #[test]
    fn f609_rezero_reason_carries_code_channels_and_time() {
        let mut lv = levels(0.0, 0.0);
        lv[0].mult = Some(0.5); // gain_left_hp
        lv.push(GainLevel { name: "gain_hf_1".into(), mult: Some(0.0), add: Some(0.01) });
        let r = rezero_close_reason(&lv, 1234);
        assert_eq!(r.code, "rezero");
        assert_eq!(r.channels, vec!["Left".to_string(), "gain_hf_1".to_string()]);
        assert_eq!(r.at_ms, 1234);
        // The display text is the unchanged c2 string.
        assert_eq!(r.text, closed_gate_reason(&lv));
    }

    #[test]
    fn mute_names_known_first_then_discovered() {
        let n = mute_names(["gain_mid", "gain_left_hp", "lim_x", "gain_hf_2", "gain_mid"]);
        assert_eq!(&n[..8], &GAIN_PARAM_NAMES.iter().map(|s| s.to_string()).collect::<Vec<_>>()[..]);
        assert_eq!(&n[8..], &["gain_hf_2".to_string(), "gain_mid".to_string()]);
    }

    #[test]
    fn parse_discovers_every_gain_stage_across_props() {
        let mut flat = Vec::new();
        for n in GAIN_PARAM_NAMES {
            flat.push(serde_json::json!(format!("{}:Mult", n)));
            flat.push(serde_json::json!(0.0));
            flat.push(serde_json::json!(format!("{}:Add", n)));
            flat.push(serde_json::json!(0.0));
        }
        let dump = serde_json::json!([{"type": "PipeWire:Interface:Node",
            "info": {"props": {"node.name": CONVOLVER_NODE_NAME},
                     "params": {"Props": [{"params": flat},
                                          {"params": ["gain_mid:Mult", 0.02, "gain_mid:Add", 0.0]}]}}}]);
        let lv = parse_pw_dump_levels(&dump.to_string()).unwrap().unwrap();
        assert_eq!(lv.len(), 9);
        assert!(!all_zero(&lv));
        assert_eq!(nonzero(&lv), vec!["gain_mid".to_string()]);
    }

    #[test]
    fn c1_nonzero_on_readback_writes_again() {
        let mut g = FakeGraph::with_live(0.3);
        let mut z = GateZero::new();
        assert_eq!(z.tick(&mut g), Tick::Wrote);
        g.apply();
        g.bounce_back = Some(0.3);
        g.apply();
        match run(&mut z, &mut g) {
            Tick::ReadbackFailed(e) => assert!(e.contains("gain_left_hp"), "{}", e),
            t => panic!("{:?}", t),
        }
        assert!(!z.confirmed());
        assert_eq!(run(&mut z, &mut g), Tick::Wrote);
        assert_eq!(run(&mut z, &mut g), Tick::Confirmed);
    }

    #[test]
    fn c1_missing_add_or_gain_is_not_confirmed() {
        let mut lv = levels(0.0, 0.0);
        lv[3].add = None;
        assert!(!all_zero(&lv));
        let mut lv = levels(0.0, 0.0);
        lv.pop();
        assert!(!all_zero(&lv));
        assert!(all_zero(&levels(0.0, 0.0)));
    }

    // -- c2: closed-gate check -------------------------------------------

    #[test]
    fn c2_closed_gate_with_mult_is_found() {
        let mut lv = levels(0.0, 0.0);
        lv[0].mult = Some(0.0203);
        assert!(closed_gate_gain_found(true, true, &lv));
        assert_eq!(nonzero(&lv), vec!["gain_left_hp".to_string()]);
    }

    #[test]
    fn c2_closed_gate_with_add_is_found() {
        let mut lv = levels(0.0, 0.0);
        lv[6].add = Some(0.01);
        assert!(closed_gate_gain_found(true, true, &lv));
    }

    #[test]
    fn c2_open_gate_is_untouched() {
        assert!(!closed_gate_gain_found(false, false, &levels(0.0203, 0.0)));
    }

    #[test]
    fn c2_straddling_read_is_untouched() {
        // Closed at read start, opened before the result is acted on: the
        // non-zero values may be the opening, so no write.
        assert!(!closed_gate_gain_found(true, false, &levels(0.0203, 0.0)));
        // Open at read start, closed since: the values are the open gate's.
        assert!(!closed_gate_gain_found(false, true, &levels(0.0203, 0.0)));
    }

    #[test]
    fn c2_reason_and_log_detail_name_the_channel() {
        let mut lv = levels(0.0, 0.0);
        lv[2].mult = Some(0.18);
        lv[7].add = Some(0.01);
        assert_eq!(closed_gate_reason(&lv),
                   "a gain was above 0 while muted; set back to 0 (Sub 1, IEM R)");
        assert_eq!(nonzero_detail(&lv), "gain_sub1_lp:Mult = 0.18, gain_iem_r:Add = 0.01");
    }

    #[test]
    fn c2_all_zero_closed_gate_is_fine() {
        assert!(!closed_gate_gain_found(true, true, &levels(0.0, 0.0)));
    }

    #[test]
    fn c2_finding_makes_the_state_unknown_until_readback() {
        let mut g = FakeGraph::with_live(0.0);
        let mut z = GateZero::new();
        run(&mut z, &mut g);
        run(&mut z, &mut g);
        assert!(z.confirmed());
        g.live = levels(0.02, 0.0);
        g.write_zeros(&mute_names(std::iter::empty()));
        z.zeros_written_after_finding();
        assert!(!z.confirmed());
        g.apply();
        assert_eq!(run(&mut z, &mut g), Tick::Confirmed);
    }

    // -- pw-dump parse ----------------------------------------------------

    #[test]
    fn parses_mult_and_add() {
        let mut flat = Vec::new();
        for n in GAIN_PARAM_NAMES {
            flat.push(serde_json::json!(format!("{}:Mult", n)));
            flat.push(serde_json::json!(0.0));
            flat.push(serde_json::json!(format!("{}:Add", n)));
            flat.push(serde_json::json!(0.0));
        }
        flat.push(serde_json::json!("lim_left_hp:th"));
        flat.push(serde_json::json!(-33.85));
        let dump = serde_json::json!([
            {"type": "PipeWire:Interface:Node",
             "info": {"props": {"node.name": "other"}, "params": {}}},
            {"type": "PipeWire:Interface:Node",
             "info": {"props": {"node.name": CONVOLVER_NODE_NAME},
                      "params": {"Props": [{"volume": 1.0}, {"params": flat}]}}}
        ]);
        let lv = parse_pw_dump_levels(&dump.to_string()).unwrap().unwrap();
        assert_eq!(lv.len(), 8);
        assert!(all_zero(&lv));
    }

    #[test]
    fn parse_without_convolver_is_none() {
        let dump = serde_json::json!([{"type": "PipeWire:Interface:Node",
            "info": {"props": {"node.name": "x"}}}]);
        assert_eq!(parse_pw_dump_levels(&dump.to_string()).unwrap(), None);
    }
}
