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

/// True when all 8 `gain_*` builtins are present with Mult and Add exactly 0.
pub fn all_zero(levels: &[GainLevel]) -> bool {
    GAIN_PARAM_NAMES.iter().all(|want| {
        levels
            .iter()
            .find(|l| l.name == *want)
            .map(|l| l.mult == Some(0.0) && l.add == Some(0.0))
            .unwrap_or(false)
    })
}

/// Names of the `gain_*` builtins that read Mult != 0 or Add != 0.
pub fn nonzero(levels: &[GainLevel]) -> Vec<String> {
    levels
        .iter()
        .filter(|l| GAIN_PARAM_NAMES.contains(&l.name.as_str()))
        .filter(|l| l.mult.map_or(false, |m| m != 0.0) || l.add.map_or(false, |a| a != 0.0))
        .map(|l| l.name.clone())
        .collect()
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
    /// Write Mult 0 and Add 0 on all 8 `gain_*`; false if a write failed.
    fn write_zeros(&mut self) -> bool;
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
                self.attempts += 1;
                if !port.write_zeros() {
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
    let mut levels: Vec<GainLevel> = GAIN_PARAM_NAMES
        .iter()
        .map(|n| GainLevel { name: n.to_string(), mult: None, add: None })
        .collect();
    let mut seen = vec![false; levels.len()];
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
            if let Some(i) = GAIN_PARAM_NAMES.iter().position(|n| *n == name) {
                seen[i] = true;
                match ctl {
                    "Mult" => levels[i].mult = val.as_f64(),
                    "Add" => levels[i].add = val.as_f64(),
                    _ => {}
                }
            }
        }
    }
    levels.retain(|l| seen[GAIN_PARAM_NAMES.iter().position(|n| *n == l.name).unwrap()]);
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
        fn write_zeros(&mut self) -> bool {
            self.writes += 1;
            self.pending = Some(levels(0.0, 0.0));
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
    fn c1_failed_readback_retries_and_stays_unknown() {
        let mut g = FakeGraph::with_live(0.3);
        g.fail_reads = 2;
        let mut z = GateZero::new();
        assert_eq!(run(&mut z, &mut g), Tick::Wrote);
        assert!(matches!(run(&mut z, &mut g), Tick::ReadbackFailed(_)));
        assert!(!z.confirmed());
        assert_eq!(run(&mut z, &mut g), Tick::Wrote);
        assert!(matches!(run(&mut z, &mut g), Tick::ReadbackFailed(_)));
        assert!(!z.confirmed());
        assert_eq!(run(&mut z, &mut g), Tick::Wrote);
        assert_eq!(run(&mut z, &mut g), Tick::Confirmed);
        assert_eq!(g.writes, 3);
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
        g.write_zeros();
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
