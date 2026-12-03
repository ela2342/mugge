//! F-348: the open_gate steps (a)-(e) on the loaded generation's records
//! (Architect brief r2 406d8e82 §5, add-3 054073b5; the AE's clarifications).
//!
//! Every limiter boots at the lowest shipped ceiling (r2 §4 C3). At
//! open_gate GM, in this order:
//! (a) refuses two filter chains (more than one pi4audio-convolver(-out));
//! (b) the guard: G1 (loaded == current, the generation's SHA256SUMS), G2 (the
//!     limiter record IS the loaded generation's: its FIR shas = the
//!     generation's), the pinned limiter settings of the SHIPPED record, the
//!     f_max rule against the generation's record;
//! (c) the CAP: per speaker channel, the generation's th and clamp must be <=
//!     the selected cap from the SHIPPED (root-owned) record, never from the
//!     generation: "amp_chain" (amp_clip_cap, default) or "shipped_speakers";
//!     and clamp = th + 0.5 dB (C3);
//! (d) writes th, clamp Min/Max and the delays (from the generation's
//!     delays.json only; the venue's delay_ms is ignored);
//! (e) reads every written value back (th and clamp within 0.01 dB, a delay
//!     within one sample) before the venue gains (f).
//! This module is pure: main.rs does the pw-dump reads and the writes.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use crate::limiter_guard::{LimiterRecord, PRE_F627_RECORD, SPEAKER_SLOTS, TH_TOLERANCE_DB};

/// The backstop clamp sits 0.5 dB above the limiter threshold (r2 §4 C3).
pub const CLAMP_ABOVE_TH_DB: f64 = 0.5;
/// The builtin delay's max-delay in the conf (seconds, r2 §4 C5).
pub const MAX_DELAY_S: f64 = 0.05;
/// One sample at 48 kHz: the delay read-back tolerance (C5).
pub const DELAY_TOLERANCE_S: f64 = 1.0 / 48_000.0;
pub const CONVOLVER: &str = "pi4audio-convolver";
pub const CONVOLVER_OUT: &str = "pi4audio-convolver-out";

/// Speaker node -> its limiter instance (the conf's chains). F-627: one
/// mono limiter per speaker node, `limiter_<node>` (the identity map).
pub const NODES: [(&str, &str); 4] = [
    ("left_hp", "limiter_left_hp"),
    ("right_hp", "limiter_right_hp"),
    ("sub1_lp", "limiter_sub1_lp"),
    ("sub2_lp", "limiter_sub2_lp"),
];

fn lin(db: f64) -> f64 {
    10f64.powf(db / 20.0)
}

fn db(x: f64) -> f64 {
    20.0 * x.log10()
}

fn slot_of(node: &str) -> String {
    format!("combined_{}.wav", node)
}

/// (a) at most one filter chain.
pub fn check_one_chain(convolvers: usize, outs: usize) -> Result<(), String> {
    if convolvers > 1 || outs > 1 {
        return Err(format!(
            "two filter chains: {} x {}, {} x {} (a second filter-chain conf is loaded)",
            convolvers, CONVOLVER, outs, CONVOLVER_OUT));
    }
    Ok(())
}

/// The loaded generation's records.
#[derive(Debug, Clone, PartialEq)]
pub struct Generation {
    pub name: String,
    /// The limiter record that applies (the generation's limiter.json, or
    /// for the unmodified seed set the shipped speakers' own ceilings).
    pub record: LimiterRecord,
    /// node -> delay (s), from delays.json (0 for the seed fallback).
    pub delays: BTreeMap<String, f64>,
    /// "limiter.json" or "shipped seed".
    pub source: &'static str,
}

fn sums_of(gen_dir: &Path, gen: &str) -> Result<BTreeMap<String, String>, String> {
    let text = std::fs::read_to_string(gen_dir.join("SHA256SUMS"))
        .map_err(|e| format!("filters: {}/SHA256SUMS: {}", gen, e))?;
    Ok(text
        .lines()
        .filter_map(|l| l.split_once("  ").map(|(h, n)| (n.trim().to_string(), h.trim().to_string())))
        .collect())
}

fn sha256_file(path: &Path) -> Result<String, String> {
    use sha2::{Digest, Sha256};
    let data = std::fs::read(path).map_err(|e| format!("{}: {}", path.display(), e))?;
    Ok(Sha256::digest(&data).iter().map(|b| format!("{:02x}", b)).collect())
}

/// A record file of the generation, verified against its SHA256SUMS.
fn verified_text(gen_dir: &Path, gen: &str, sums: &BTreeMap<String, String>, name: &str)
    -> Result<Option<String>, String>
{
    let path = gen_dir.join(name);
    if !path.exists() {
        return Ok(None);
    }
    let want = sums
        .get(name)
        .ok_or_else(|| format!("filters: {}/{} is not in SHA256SUMS", gen, name))?;
    if &sha256_file(&path)? != want {
        return Err(format!("loaded filters do not match their checksums: {}/{}", gen, name));
    }
    std::fs::read_to_string(&path).map(Some).map_err(|e| format!("{}/{}: {}", gen, name, e))
}

/// Parse delays.json ({node: seconds}); C5: finite, >= 0, <= max-delay.
pub fn parse_delays(text: &str) -> Result<BTreeMap<String, f64>, String> {
    let v: serde_json::Value = serde_json::from_str(text).map_err(|e| format!("delays.json: {}", e))?;
    let obj = v.as_object().ok_or_else(|| "delays.json: not an object".to_string())?;
    let mut out = BTreeMap::new();
    for (node, d) in obj {
        if !NODES.iter().any(|(n, _)| n == node) {
            return Err(format!("delays.json: unknown channel {}", node));
        }
        let d = d.as_f64().ok_or_else(|| format!("delays.json: {} is not a number", node))?;
        if !d.is_finite() || d < 0.0 || d > MAX_DELAY_S {
            return Err(format!("delays.json: {} = {} s (allowed 0..{} s)", node, d, MAX_DELAY_S));
        }
        out.insert(node.clone(), d);
    }
    Ok(out)
}

/// The record of the unmodified seed set: the shipped record itself (owner
/// rule #99: every limiter boots at its own speaker + amp value, a silent
/// slot's clamp at 0).
fn seed_record(shipped: &LimiterRecord) -> Result<LimiterRecord, String> {
    Ok(shipped.clone())
}

/// The loaded generation and its records, after G1 (loaded == current, the
/// speaker WAVs and the record files match SHA256SUMS) and G2 (the record's
/// FIR shas = this generation's).
pub fn load_generation(dir: &Path, loaded_marker: &Path, shipped: &LimiterRecord)
    -> Result<Generation, String>
{
    let loaded = std::fs::read_to_string(loaded_marker)
        .ok()
        .and_then(|s| gen_name_of(&s))
        .ok_or_else(|| "filters: the generation PipeWire loaded is unknown (restart needed)".to_string())?;
    let current = current_gen(dir)?;
    if current != loaded {
        return Err(format!("filters changed, restart needed (loaded {}, current {})", loaded, current));
    }
    load_generation_as(dir, loaded, shipped)
}

fn current_gen(dir: &Path) -> Result<String, String> {
    std::fs::read_link(dir.join("current"))
        .ok()
        .and_then(|p| gen_name_of(&p.to_string_lossy()))
        .ok_or_else(|| "filters: no current coefficient generation".to_string())
}

/// G1's checks on one named generation (the SHA256SUMS, the record, G2),
/// without the marker: load_generation after its loaded == current check,
/// and F-628's read-only status check on a same-audio `current`.
pub fn load_generation_as(dir: &Path, loaded: String, shipped: &LimiterRecord)
    -> Result<Generation, String>
{
    let gen_dir: PathBuf = dir.join(&loaded);
    let sums = sums_of(&gen_dir, &loaded)?;
    let mut wav_shas = BTreeMap::new();
    for slot in SPEAKER_SLOTS {
        let want = sums
            .get(slot)
            .ok_or_else(|| format!("filters: {}/SHA256SUMS lacks {}", loaded, slot))?;
        let got = sha256_file(&gen_dir.join(slot))?;
        if &got != want {
            return Err(format!("loaded filters do not match their checksums: {}/{}", loaded, slot));
        }
        wav_shas.insert(slot.to_string(), got);
    }
    match verified_text(&gen_dir, &loaded, &sums, "limiter.json")? {
        Some(text) => {
            // F-627: a record from before the per-speaker limiters gets the
            // plain text alone (the owner's fix is one click: publish again).
            let record = LimiterRecord::parse(&text).map_err(|e| {
                if e == PRE_F627_RECORD { e } else { format!("{}/limiter.json: {}", loaded, e) }
            })?;
            for slot in SPEAKER_SLOTS {
                if record.fir_sha256.get(slot) != wav_shas.get(slot) {
                    return Err(format!(
                        "the limiter record is not this generation's: {}/limiter.json {} (republish)",
                        loaded, slot));
                }
            }
            let delays = match verified_text(&gen_dir, &loaded, &sums, "delays.json")? {
                Some(t) => parse_delays(&t).map_err(|e| format!("{}/{}", loaded, e))?,
                None => return Err(format!("filters: {}/delays.json missing (republish)", loaded)),
            };
            Ok(Generation { name: loaded, record, delays, source: "limiter.json" })
        }
        None => {
            // A generation without its own record (the seed, or one
            // published before F-348): only the unmodified shipped set.
            let seed = SPEAKER_SLOTS
                .iter()
                .all(|s| shipped.fir_sha256.get(*s) == wav_shas.get(*s));
            if !seed {
                return Err(format!(
                    "filters: {} has no limiter record (publish the filters again)", loaded));
            }
            Ok(Generation {
                name: loaded,
                record: seed_record(shipped)?,
                delays: NODES.iter().map(|(n, _)| (n.to_string(), 0.0)).collect(),
                source: "shipped seed",
            })
        }
    }
}

/// F-628: the 5 filter files PipeWire's convolver opens through `current/`.
pub const FILTER_FILES: [&str; 5] = [
    "combined_left_hp.wav", "combined_right_hp.wav", "combined_sub1_lp.wav",
    "combined_sub2_lp.wav", "dirac.wav",
];

/// A generation name "g<N>" (N > 0, no leading zero) from a marker line or
/// a `current` link target.
fn gen_name_of(s: &str) -> Option<String> {
    let name = s.trim().trim_end_matches('/').rsplit('/').next()?.to_string();
    let d = name.strip_prefix('g')?;
    (!d.is_empty() && d.chars().all(|c| c.is_ascii_digit()) && !d.starts_with('0')).then_some(name)
}

/// F-628 (Arch, AE): a limiter-only change needs no PipeWire restart. When
/// the generation PipeWire loaded (the marker) is not `current`, the gate is
/// CLOSED, and all 5 filter files of the two generations' own dirs
/// (dir/g<loaded>/, dir/g<current>/; never through `current`) hold EXACTLY
/// the same audio (wav_audio::same_audio: format + samples, not bytes),
/// PipeWire already plays what g<current> holds: the marker is replaced
/// atomically (a temp file in its dir, fsync, rename) and G1 then checks
/// g<current> as usual. Ok(Some((from, to))) when the marker moved;
/// Ok(None) when there is nothing to do (loaded == current); Err(reason)
/// when it stays (gate open, a file differs or cannot be read, the marker
/// unreadable or not writable): then G1 refuses as before, restart needed.
pub fn adopt_same_audio(dir: &Path, loaded_marker: &Path, gate_closed: bool)
    -> Result<Option<(String, String)>, String>
{
    let (loaded, current) = match marker_and_current(dir, loaded_marker)? {
        None => return Ok(None),
        Some(p) => p,
    };
    if !gate_closed {
        return Err(format!("{} -> {}: the gate is open", loaded, current));
    }
    compare_generations(dir, &loaded, &current)?;
    let name = loaded_marker
        .file_name()
        .ok_or("the marker path has no file name")?
        .to_string_lossy()
        .to_string();
    let tmp = loaded_marker.with_file_name(format!(".{}.f628.{}", name, std::process::id()));
    let write = || -> std::io::Result<()> {
        use std::io::Write;
        let mut f = std::fs::File::create(&tmp)?;
        f.write_all(format!("{}\n", current).as_bytes())?;
        f.sync_all()?;
        std::fs::rename(&tmp, loaded_marker)
    };
    if let Err(e) = write() {
        let _ = std::fs::remove_file(&tmp);
        return Err(format!("{} -> {}: marker not replaced ({})", loaded, current, e));
    }
    Ok(Some((loaded, current)))
}

/// (loaded, current) when they differ; None when equal.
fn marker_and_current(dir: &Path, loaded_marker: &Path) -> Result<Option<(String, String)>, String> {
    let loaded = std::fs::read_to_string(loaded_marker)
        .ok()
        .and_then(|s| gen_name_of(&s))
        .ok_or("the loaded generation is unknown")?;
    let current = current_gen(dir).map_err(|_| "no current coefficient generation".to_string())?;
    Ok((loaded != current).then_some((loaded, current)))
}

/// Ok when all 5 filter files of dir/g<loaded>/ and dir/g<current>/ hold
/// exactly the same audio; Err(why) otherwise.
fn compare_generations(dir: &Path, loaded: &str, current: &str) -> Result<(), String> {
    for f in FILTER_FILES {
        let (a, b) = (dir.join(loaded).join(f), dir.join(current).join(f));
        match crate::wav_audio::same_audio(&a, &b) {
            Ok(true) => {}
            Ok(false) => return Err(format!("{} -> {}: {} differs", loaded, current, f)),
            Err(e) => return Err(format!("{} -> {}: {} not compared ({})", loaded, current, f, e)),
        }
    }
    Ok(())
}

/// F-628, Arch ruling (the 30-s status check): READ-ONLY. Some((loaded,
/// current)) when the marker is not `current` but the two generations hold
/// exactly the same audio, i.e. no restart is needed and the new settings
/// apply at the next Open Gate. The marker is never touched here; it moves
/// only in adopt_same_audio on open_gate with the gate closed.
pub fn pending_same_audio(dir: &Path, loaded_marker: &Path) -> Option<(String, String)> {
    let (loaded, current) = marker_and_current(dir, loaded_marker).ok()??;
    compare_generations(dir, &loaded, &current).ok()?;
    Some((loaded, current))
}

/// The f_max rule (G2, Arch d5131c54): every speaker channel's f_max in the
/// generation's meta.json <= the f_max its record's th was computed from.
pub fn check_f_max(gen_dir: &Path, gen: &Generation) -> Result<(), String> {
    const SLACK_HZ: f64 = 0.5;
    let meta: serde_json::Value = std::fs::read_to_string(gen_dir.join("meta.json"))
        .ok()
        .and_then(|t| serde_json::from_str(&t).ok())
        .ok_or_else(|| format!("filters: {}/meta.json unreadable", gen.name))?;
    for slot in SPEAKER_SLOTS {
        let built = gen.record.f_max_hz.get(slot).copied().flatten();
        let loaded = match meta.get("f_max_hz").and_then(|m| m.get(slot)) {
            None => return Err(format!(
                "these filters need a limiter update (rebuild): {}/{} has no f_max", gen.name, slot)),
            Some(v) => v.as_f64(),
        };
        let ok = match (loaded, built) {
            (None, _) => true,
            (Some(_), None) => false,
            (Some(l), Some(b)) => l <= b + SLACK_HZ,
        };
        if !ok {
            return Err(format!(
                "these filters need a limiter update (rebuild): {} f_max {:?} Hz > built {:?} Hz",
                slot, loaded, built));
        }
    }
    Ok(())
}

/// (b) the pinned limiter settings of the SHIPPED record (every control but
/// th) on the running convolver; a limiter without th = missing.
pub fn check_pinned(shipped: &LimiterRecord, params: &BTreeMap<String, f64>) -> Result<(), String> {
    const TOL: f64 = 1e-6;
    for (inst, ctl) in &shipped.instances {
        if !params.contains_key(&format!("{}:th", inst)) {
            return Err(format!("limiter missing: {} (not in the running convolver)", inst));
        }
        for (k, want) in ctl {
            if k == "th" {
                continue;
            }
            match params.get(&format!("{}:{}", inst, k)) {
                Some(v) if (v - want).abs() <= TOL => {}
                Some(v) => return Err(format!("limiter mismatch: {} {} {} vs record {}", inst, k, v, want)),
                None => return Err(format!("limiter mismatch: {} {} not readable", inst, k)),
            }
        }
    }
    // F-348 C5 (AE 2e316366): the delays' pinned Feedback/Feedforward.
    for (node, ctl) in &shipped.delays {
        if !params.contains_key(&format!("{}:Delay (s)", node)) {
            return Err(format!("delay missing: {} (not in the running convolver)", node));
        }
        for k in ["Feedback", "Feedforward"] {
            let want = ctl.get(k).copied().unwrap_or(0.0);
            match params.get(&format!("{}:{}", node, k)) {
                Some(v) if (v - want).abs() <= TOL => {}
                Some(v) => return Err(format!("delay mismatch: {} {} {} vs record {}", node, k, v, want)),
                None => return Err(format!("delay mismatch: {} {} not readable", node, k)),
            }
        }
    }
    Ok(())
}

/// What the conf boots with (the shipped record): every limiter's boot th,
/// the boot clamps, the boot delays. The values GM "last wrote" before its
/// first open_gate (Arch: the 30-s check compares the running ones to these).
pub fn boot_writes(shipped: &LimiterRecord, params: &BTreeMap<String, f64>) -> Vec<Write> {
    let mut w = Vec::new();
    for (inst, ctl) in &shipped.instances {
        if let Some(th) = ctl.get("th") {
            w.push(Write { key: format!("{}:th", inst), value: *th, kind: WriteKind::Level });
        }
    }
    for (clamp, v) in &shipped.backstop {
        w.push(Write { key: format!("{}:Min", clamp), value: -v, kind: WriteKind::Level });
        w.push(Write { key: format!("{}:Max", clamp), value: *v, kind: WriteKind::Level });
    }
    for (node, ctl) in &shipped.delays {
        let key = format!("{}:Delay (s)", node);
        if params.contains_key(&key) {
            w.push(Write { key, value: ctl.get("Delay (s)").copied().unwrap_or(0.0), kind: WriteKind::Delay });
        }
    }
    w
}

/// The 30-s drift check (Arch): the running th/clamp/delay = what GM last
/// wrote (or the boot values). A difference names the control.
pub fn check_drift(expected: &[Write], params: &BTreeMap<String, f64>) -> Result<(), String> {
    check_readback(expected, params).map_err(|e| {
        let inst = expected
            .iter()
            .find(|w| e.contains(&w.key))
            .map(|w| w.key.split(':').next().unwrap_or("").to_string())
            .unwrap_or_default();
        // limiter_<x> keeps the indicators' "limiter mismatch: <instance>".
        format!("limiter mismatch: {} drifted from what GM last wrote ({})", inst, e)
    })
}

/// The cap for one node from the shipped record's selector.
pub fn cap_for(shipped: &LimiterRecord, node: &str) -> Result<f64, String> {
    let c = shipped
        .caps
        .get(node)
        .ok_or_else(|| format!("the shipped limiter record has no cap for {}", node))?;
    match shipped.cap_source.as_deref() {
        Some("amp_chain") => Ok(c.amp_clip_cap),
        Some("shipped_speakers") => Ok(c.shipped_ceiling),
        other => Err(format!("the shipped limiter record's cap_source {:?} is not amp_chain or shipped_speakers", other)),
    }
}

/// One value GM writes at open_gate and reads back.
#[derive(Debug, Clone, PartialEq)]
pub struct Write {
    pub key: String,
    pub value: f64,
    pub kind: WriteKind,
}

#[derive(Debug, Clone, Copy, PartialEq)]
pub enum WriteKind {
    /// within 0.01 dB
    Level,
    /// within one sample
    Delay,
}

/// (c) the cap and (d) the writes: th per instance, clamp Min/Max per node,
/// a delay per node (only if the running conf has the delay nodes; else
/// every delay must be 0).
pub fn plan_writes(shipped: &LimiterRecord, gen: &Generation, params: &BTreeMap<String, f64>)
    -> Result<Vec<Write>, String>
{
    let tol = lin(TH_TOLERANCE_DB);
    let mut writes = Vec::new();
    for (node, inst) in NODES {
        let th = *gen
            .record
            .instances
            .get(inst)
            .and_then(|c| c.get("th"))
            .ok_or_else(|| format!("{}: the limiter record has no {} th", gen.name, inst))?;
        let clamp = *gen
            .record
            .backstop
            .get(&format!("clamp_{}", node))
            .ok_or_else(|| format!("{}: the limiter record has no clamp_{}", gen.name, node))?;
        if !(th > 0.0) || clamp < 0.0 || !clamp.is_finite() {
            return Err(format!("{}: {} th {} / clamp {} not valid", gen.name, node, th, clamp));
        }
        if clamp == 0.0 {
            // Owner rule (#99): a SILENT slot (no speaker / no power data):
            // the clamp passes nothing, whatever the limiter's th.
            writes.push(Write { key: format!("{}:th", inst), value: th, kind: WriteKind::Level });
            writes.push(Write { key: format!("clamp_{}:Min", node), value: 0.0, kind: WriteKind::Level });
            writes.push(Write { key: format!("clamp_{}:Max", node), value: 0.0, kind: WriteKind::Level });
            // AE (D-124): a HARD zero, not only the clamp: the slot's gain is
            // forced to Mult 0 + Add 0 (never the venue gain) and read back.
            writes.push(Write { key: format!("gain_{}:Mult", node), value: 0.0, kind: WriteKind::Level });
            writes.push(Write { key: format!("gain_{}:Add", node), value: 0.0, kind: WriteKind::Level });
            let key = format!("delay_{}:Delay (s)", node);
            if params.contains_key(&key) {
                writes.push(Write { key, value: gen.delays.get(node).copied().unwrap_or(0.0), kind: WriteKind::Delay });
            }
            continue;
        }
        let cap = cap_for(shipped, node)?;
        if th > cap * tol {
            return Err(format!(
                "limiter above the cap: {} th {:.2} dBFS > {:.2} dBFS ({})",
                node, db(th), db(cap), shipped.cap_source.as_deref().unwrap_or("")));
        }
        if (db(clamp) - db(th) - CLAMP_ABOVE_TH_DB).abs() > TH_TOLERANCE_DB {
            return Err(format!(
                "limiter mismatch: clamp_{} {:.2} dBFS is not th + {} dB ({:.2} dBFS)",
                node, db(clamp), CLAMP_ABOVE_TH_DB, db(th) + CLAMP_ABOVE_TH_DB));
        }
        if clamp > cap * lin(CLAMP_ABOVE_TH_DB) * tol {
            return Err(format!("limiter above the cap: clamp_{} {:.2} dBFS", node, db(clamp)));
        }
        writes.push(Write { key: format!("{}:th", inst), value: th, kind: WriteKind::Level });
        writes.push(Write { key: format!("clamp_{}:Min", node), value: -clamp, kind: WriteKind::Level });
        writes.push(Write { key: format!("clamp_{}:Max", node), value: clamp, kind: WriteKind::Level });
        let d = gen.delays.get(node).copied().unwrap_or(0.0);
        let key = format!("delay_{}:Delay (s)", node);
        if params.contains_key(&key) {
            writes.push(Write { key, value: d, kind: WriteKind::Delay });
        } else if d != 0.0 {
            return Err(format!("{}: delay {} s for {} needs the delay nodes (not in the running conf)",
                gen.name, d, node));
        }
    }
    Ok(writes)
}

/// (e) every write read back: levels within 0.01 dB (Min by magnitude),
/// delays within one sample. The first difference is the reason.
pub fn check_readback(writes: &[Write], params: &BTreeMap<String, f64>) -> Result<(), String> {
    for w in writes {
        let got = *params
            .get(&w.key)
            .ok_or_else(|| format!("read-back: {} not readable", w.key))?;
        let ok = match w.kind {
            WriteKind::Level if w.value == 0.0 => got == 0.0,   // a silent clamp: exactly 0
            WriteKind::Level => {
                got.signum() == w.value.signum() && (db(got.abs()) - db(w.value.abs())).abs() <= TH_TOLERANCE_DB
            }
            WriteKind::Delay => (got - w.value).abs() <= DELAY_TOLERANCE_S,
        };
        if !ok {
            return Err(format!("read-back: {} = {} (wrote {})", w.key, got, w.value));
        }
    }
    Ok(())
}

/// AD N1 (#99, team-lead's option 2): what the running values may be when
/// GM has written nothing since ITS start: the conf's boot values (a fresh
/// PipeWire), or the current generation's plan (a GM-only restart: the old
/// GM's writes are still live). Returns the index of the first match, or
/// the drift against the last candidate. No writes.
pub fn check_drift_any(candidates: &[&[Write]], params: &BTreeMap<String, f64>) -> Result<usize, String> {
    let mut last = Err("no expected values".to_string());
    for (i, c) in candidates.iter().enumerate() {
        match check_drift(c, params) {
            Ok(()) => return Ok(i),
            Err(e) => last = Err(e),
        }
    }
    last
}

/// The gain stages a plan forces silent (D-124): `gain_<node>` whose
/// Mult is written 0 by the plan. open_gate and a hot venue switch never
/// write the venue gain there.
pub fn silent_gains(writes: &[Write]) -> Vec<String> {
    writes
        .iter()
        .filter(|w| w.value == 0.0 && w.key.starts_with("gain_") && w.key.ends_with(":Mult"))
        .map(|w| w.key.trim_end_matches(":Mult").to_string())
        .collect()
}

/// The per-channel facts the web UI indicators use (the backstop-hit
/// threshold follows the RUNNING clamps after open_gate).
pub fn active_channels(gen: &Generation) -> BTreeMap<String, f64> {
    NODES
        .iter()
        .filter_map(|(node, _)| gen.record.backstop.get(&format!("clamp_{}", node)).map(|c| (node.to_string(), *c)))
        .collect()
}

#[cfg(test)]
mod tests {
    use super::*;

    const SHIPPED: &str = include_str!("../tests/fixtures/limiter-record.json");

    fn shipped() -> LimiterRecord {
        LimiterRecord::parse(SHIPPED).unwrap()
    }

    fn with_source(src: &str) -> LimiterRecord {
        let mut r = shipped();
        r.cap_source = Some(src.to_string());
        r
    }

    /// A generation whose record is the shipped speakers' (the seed).
    fn seed_gen() -> Generation {
        Generation {
            name: "g1".into(),
            record: seed_record(&shipped()).unwrap(),
            delays: NODES.iter().map(|(n, _)| (n.to_string(), 0.0)).collect(),
            source: "shipped seed",
        }
    }

    /// A generation with the sub th set to `sub_db` (and its clamps).
    fn gen_with_sub(sub_db: f64) -> Generation {
        let mut g = seed_gen();
        for (node, inst) in [("sub1_lp", "limiter_sub1_lp"), ("sub2_lp", "limiter_sub2_lp")] {
            g.record.instances.get_mut(inst).unwrap().insert("th".into(), lin(sub_db));
            g.record.backstop.insert(format!("clamp_{}", node), lin(sub_db + CLAMP_ABOVE_TH_DB));
        }
        g
    }

    fn running(with_delays: bool) -> BTreeMap<String, f64> {
        let mut p = BTreeMap::new();
        for (inst, ctl) in &shipped().instances {
            for (k, v) in ctl {
                p.insert(format!("{}:{}", inst, k), *v);
            }
        }
        if with_delays {
            for (n, _) in NODES {
                p.insert(format!("delay_{}:Delay (s)", n), 0.0);
                p.insert(format!("delay_{}:Feedback", n), 0.0);
                p.insert(format!("delay_{}:Feedforward", n), 0.0);
            }
        }
        p
    }

    #[test]
    fn delay_pins_from_the_shipped_record() {
        let s = shipped();
        let mut p = running(true);
        assert_eq!(check_pinned(&s, &p), Ok(()));
        p.insert("delay_sub1_lp:Feedback".into(), 0.5);
        assert_eq!(check_pinned(&s, &p).unwrap_err(), "delay mismatch: delay_sub1_lp Feedback 0.5 vs record 0");
        let mut q = running(false);
        assert!(check_pinned(&s, &q).unwrap_err().starts_with("delay missing: delay_"));
        q.clear();
        assert!(check_pinned(&s, &q).is_err());
    }

    #[test]
    fn drift_against_the_boot_values_and_the_last_writes() {
        let s = shipped();
        let mut p = running(true);
        for (clamp, v) in &s.backstop {
            p.insert(format!("{}:Min", clamp), -v);
            p.insert(format!("{}:Max", clamp), *v);
        }
        let boot = boot_writes(&s, &p);
        assert_eq!(check_drift(&boot, &p), Ok(()));         // at boot: no red chips
        let mut q = p.clone();
        q.insert("limiter_sub1_lp:th".into(), 0.5);
        let e = check_drift(&boot, &q).unwrap_err();
        assert!(e.starts_with("limiter mismatch: limiter_sub1_lp drifted"), "{}", e);
        // After an open: the plan's writes are what GM last wrote.
        // A generation with other sub limits (the seed now equals the boot).
        let w = plan_writes(&s, &gen_with_sub(-20.0), &p).unwrap();
        let after: BTreeMap<String, f64> = w.iter().map(|w| (w.key.clone(), w.value)).collect();
        let mut r = p.clone();
        r.extend(after);
        assert_eq!(check_drift(&w, &r), Ok(()));
        assert!(check_drift(&boot, &r).is_err(), "the opened values are not the boot values");
    }

    #[test]
    fn after_a_gm_only_restart_the_live_plan_values_are_no_drift() {
        // AD N1: GM restarted, PipeWire kept the old GM's writes (the plan).
        let s = shipped();
        let mut p = running(true);
        for (clamp, v) in &s.backstop {
            p.insert(format!("{}:Min", clamp), -v);
            p.insert(format!("{}:Max", clamp), *v);
        }
        let boot = boot_writes(&s, &p);
        let plan = plan_writes(&s, &gen_with_sub(-20.0), &p).unwrap();
        let mut live = p.clone();
        live.extend(plan.iter().map(|w| (w.key.clone(), w.value)));
        assert!(check_drift(&boot, &live).is_err(), "against the boot values alone: a false red");
        assert_eq!(check_drift_any(&[&boot, &plan], &live), Ok(1));
        assert_eq!(check_drift_any(&[&boot, &plan], &p), Ok(0));      // a fresh PipeWire
        let mut odd = live.clone();
        odd.insert("limiter_sub2_lp:th".into(), 0.9);
        assert!(check_drift_any(&[&boot, &plan], &odd).unwrap_err().starts_with("limiter mismatch: limiter_sub2_lp"));
    }

    #[test]
    fn silent_slot_writes_clamp_0_and_reads_it_back_exactly() {
        let w = plan_writes(&shipped(), &seed_gen(), &running(true)).unwrap();
        // D-124: the gain is forced to 0 too, and named for open_gate.
        for k in ["gain_sub2_lp:Mult", "gain_sub2_lp:Add"] {
            assert!(w.iter().any(|w| w.key == k && w.value == 0.0), "{}", k);
        }
        assert_eq!(silent_gains(&w), vec!["gain_sub2_lp".to_string()]);
        let min = w.iter().find(|w| w.key == "clamp_sub2_lp:Min").unwrap();
        let max = w.iter().find(|w| w.key == "clamp_sub2_lp:Max").unwrap();
        assert_eq!((min.value, max.value), (0.0, 0.0));
        let mut p: BTreeMap<String, f64> = w.iter().map(|w| (w.key.clone(), w.value)).collect();
        assert_eq!(check_readback(&w, &p), Ok(()));
        p.insert("clamp_sub2_lp:Max".into(), 0.001);
        assert!(check_readback(&w, &p).unwrap_err().starts_with("read-back: clamp_sub2_lp:Max"));
    }

    #[test]
    fn a_two_chains_refused() {
        assert_eq!(check_one_chain(1, 1), Ok(()));
        assert!(check_one_chain(2, 1).unwrap_err().starts_with("two filter chains"));
        assert!(check_one_chain(1, 2).is_err());
    }

    #[test]
    fn seed_record_is_the_shipped_speakers() {
        let g = seed_gen();
        let th = |i: &str| db(g.record.instances[i]["th"]);
        // Owner rule #99: each slot its own speaker + amp value; sub 2 has no
        // speaker in the boot profile, so it is SILENT (clamp 0).
        assert_eq!(g.record.backstop["clamp_sub2_lp"], 0.0);
        assert!((th("limiter_left_hp") + 33.85).abs() < 0.01);
        assert!((th("limiter_right_hp") + 33.85).abs() < 0.01);
        assert!((th("limiter_sub1_lp") + 14.873).abs() < 0.005);   // role K_isp (AE 39e268c3)
        assert!((db(g.record.backstop["clamp_sub1_lp"]) - th("limiter_sub1_lp") - 0.5).abs() < 0.01);
    }

    #[test]
    fn b_pinned_from_the_shipped_record() {
        let s = shipped();
        let mut p = running(true);
        assert_eq!(check_pinned(&s, &p), Ok(()));
        p.insert("limiter_sub1_lp:enabled".into(), 0.0);
        assert_eq!(check_pinned(&s, &p).unwrap_err(), "limiter mismatch: limiter_sub1_lp enabled 0 vs record 1");
        let mut p = running(true);
        p.remove("limiter_right_hp:th");
        assert!(check_pinned(&s, &p).unwrap_err().starts_with("limiter missing: limiter_right_hp"));
        // A running th other than the boot th is fine here: (e) checks it.
        let mut p = running(true);
        p.insert("limiter_sub1_lp:th".into(), 0.5);
        assert_eq!(check_pinned(&s, &p), Ok(()));
    }

    #[test]
    fn c_the_shipped_profile_passes_both_cap_sources() {
        for src in ["amp_chain", "shipped_speakers"] {
            let w = plan_writes(&with_source(src), &seed_gen(), &running(false)).unwrap();
            // 4 th (F-627: one limiter per speaker) + 8 clamp Min/Max + the
            // silent sub 2's gain Mult/Add (D-124).
            assert_eq!(w.len(), 4 + 8 + 2, "{}: {:?}", src, w);
        }
    }

    #[test]
    fn c_above_the_amp_cap_refused() {
        let e = plan_writes(&with_source("amp_chain"), &gen_with_sub(-14.0), &running(false)).unwrap_err();
        assert!(e.starts_with("limiter above the cap: sub1_lp"), "{}", e);
    }

    #[test]
    fn c_louder_than_today_but_within_the_amp_cap() {
        // Mains raised from -33.85 to -25 dBFS: below the mains amp cap
        // (-17.8 dBFS), above today's speakers.
        let mut g = seed_gen();
        for n in ["left_hp", "right_hp"] {
            g.record.instances.get_mut(&format!("limiter_{}", n)).unwrap().insert("th".into(), lin(-25.0));
            g.record.backstop.insert(format!("clamp_{}", n), lin(-24.5));
        }
        assert!(plan_writes(&with_source("amp_chain"), &g, &running(false)).is_ok());
        let e = plan_writes(&with_source("shipped_speakers"), &g, &running(false)).unwrap_err();
        assert!(e.starts_with("limiter above the cap: left_hp"), "{}", e);
    }

    #[test]
    fn c_clamp_not_th_plus_half_db_refused() {
        let mut g = seed_gen();
        g.record.backstop.insert("clamp_left_hp".into(), g.record.instances["limiter_left_hp"]["th"] * lin(1.0));
        let e = plan_writes(&shipped(), &g, &running(false)).unwrap_err();
        assert!(e.starts_with("limiter mismatch: clamp_left_hp"), "{}", e);
    }

    #[test]
    fn c_bad_cap_source_refused() {
        let mut s = shipped();
        s.cap_source = None;
        assert!(plan_writes(&s, &seed_gen(), &running(false)).unwrap_err().contains("cap_source"));
    }

    #[test]
    fn d_delays_written_only_with_delay_nodes() {
        let mut g = seed_gen();
        let w = plan_writes(&shipped(), &g, &running(true)).unwrap();
        assert_eq!(w.iter().filter(|w| w.kind == WriteKind::Delay).count(), 4);
        g.delays.insert("sub1_lp".into(), 0.003);
        let e = plan_writes(&shipped(), &g, &running(false)).unwrap_err();
        assert!(e.contains("needs the delay nodes"), "{}", e);
        let w = plan_writes(&shipped(), &g, &running(true)).unwrap();
        assert!(w.iter().any(|w| w.key == "delay_sub1_lp:Delay (s)" && w.value == 0.003));
    }

    #[test]
    fn delays_json_bounds() {
        assert!(parse_delays(r#"{"sub1_lp": 0.004}"#).is_ok());
        assert!(parse_delays(r#"{"sub1_lp": -0.001}"#).is_err());
        assert!(parse_delays(r#"{"sub1_lp": 0.06}"#).unwrap_err().contains("allowed 0..0.05"));
        assert!(parse_delays(r#"{"sub1_lp": "x"}"#).is_err());
        assert!(parse_delays(r#"{"hp_l": 0.001}"#).is_err());
    }

    #[test]
    fn e_readback_tolerances() {
        let w = plan_writes(&shipped(), &seed_gen(), &running(true)).unwrap();
        let mut p: BTreeMap<String, f64> = w.iter().map(|w| (w.key.clone(), w.value)).collect();
        assert_eq!(check_readback(&w, &p), Ok(()));
        // th 0.005 dB off: fine; 0.02 dB off: refused.
        let k = "limiter_sub1_lp:th".to_string();
        let th = p[&k];
        p.insert(k.clone(), th * lin(0.005));
        assert_eq!(check_readback(&w, &p), Ok(()));
        p.insert(k.clone(), th * lin(0.02));
        assert!(check_readback(&w, &p).unwrap_err().starts_with("read-back: limiter_sub1_lp:th"));
        // A delay one sample off is fine, two are not.
        let mut p: BTreeMap<String, f64> = w.iter().map(|w| (w.key.clone(), w.value)).collect();
        p.insert("delay_left_hp:Delay (s)".into(), DELAY_TOLERANCE_S);
        assert_eq!(check_readback(&w, &p), Ok(()));
        p.insert("delay_left_hp:Delay (s)".into(), 2.5 * DELAY_TOLERANCE_S);
        assert!(check_readback(&w, &p).is_err());
        // The clamp Min must be negative.
        let mut p: BTreeMap<String, f64> = w.iter().map(|w| (w.key.clone(), w.value)).collect();
        let m = p["clamp_left_hp:Min"];
        p.insert("clamp_left_hp:Min".into(), -m);
        assert!(check_readback(&w, &p).is_err());
    }

    // -- load_generation on a temp store ------------------------------------

    fn store(records: bool, tamper: Option<&str>) -> (PathBuf, PathBuf) {
        use sha2::{Digest, Sha256};
        static N: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
        let base = std::env::temp_dir().join(format!("gm-open-{}-{}", std::process::id(),
            N.fetch_add(1, std::sync::atomic::Ordering::Relaxed)));
        let _ = std::fs::remove_dir_all(&base);
        let g = base.join("g3");
        std::fs::create_dir_all(&g).unwrap();
        let sha = |d: &[u8]| -> String { Sha256::digest(d).iter().map(|b| format!("{:02x}", b)).collect() };
        let mut sums = String::new();
        let mut fir = serde_json::Map::new();
        for (i, s) in SPEAKER_SLOTS.iter().enumerate() {
            let data = vec![i as u8 + 7; 64];
            std::fs::write(g.join(s), &data).unwrap();
            sums.push_str(&format!("{}  {}\n", sha(&data), s));
            fir.insert(s.to_string(), serde_json::json!(sha(&data)));
        }
        if records {
            let mut rec: serde_json::Value = serde_json::from_str(SHIPPED).unwrap();
            rec["fir_sha256"] = serde_json::Value::Object(fir);
            if tamper == Some("record-shas") {
                rec["fir_sha256"]["combined_sub1_lp.wav"] = serde_json::json!("0".repeat(64));
            }
            if tamper == Some("pre-f627") {
                // A generation published before F-627: one stereo mains limiter.
                let i = rec["instances"].clone();
                rec["instances"] = serde_json::json!({"limiter_mains": i["limiter_left_hp"],
                    "limiter_sub1": i["limiter_sub1_lp"], "limiter_sub2": i["limiter_sub2_lp"]});
            }
            let rec = rec.to_string();
            let delays = r#"{"left_hp": 0.0, "right_hp": 0.0, "sub1_lp": 0.002, "sub2_lp": 0.0}"#;
            std::fs::write(g.join("limiter.json"), &rec).unwrap();
            std::fs::write(g.join("delays.json"), delays).unwrap();
            sums.push_str(&format!("{}  limiter.json\n", sha(rec.as_bytes())));
            sums.push_str(&format!("{}  delays.json\n", sha(delays.as_bytes())));
            if tamper == Some("limiter.json") {
                std::fs::write(g.join("limiter.json"), "{}").unwrap();
            }
        }
        std::fs::write(g.join("SHA256SUMS"), sums).unwrap();
        std::os::unix::fs::symlink("g3", base.join("current")).unwrap();
        let marker = base.join("loaded");
        std::fs::write(&marker, "g3\n").unwrap();
        (base, marker)
    }

    #[test]
    fn b_pre_f627_record_asks_to_publish_again() {
        let (base, marker) = store(true, Some("pre-f627"));
        let e = load_generation(&base, &marker, &shipped()).unwrap_err();
        assert_eq!(e, "these filters were published before the per-speaker limiters; publish them again");
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn b_generation_with_its_own_records() {
        let (base, marker) = store(true, None);
        let g = load_generation(&base, &marker, &shipped()).unwrap();
        assert_eq!(g.source, "limiter.json");
        assert_eq!(g.delays["sub1_lp"], 0.002);
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn b_record_of_another_generation_refused() {
        let (base, marker) = store(true, Some("record-shas"));
        let e = load_generation(&base, &marker, &shipped()).unwrap_err();
        assert!(e.starts_with("the limiter record is not this generation's"), "{}", e);
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn b_tampered_record_refused() {
        let (base, marker) = store(true, Some("limiter.json"));
        let e = load_generation(&base, &marker, &shipped()).unwrap_err();
        assert_eq!(e, "loaded filters do not match their checksums: g3/limiter.json");
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn b_no_record_and_not_the_seed_refused() {
        let (base, marker) = store(false, None);
        let e = load_generation(&base, &marker, &shipped()).unwrap_err();
        assert!(e.contains("has no limiter record"), "{}", e);
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn b_changed_but_not_restarted_refused() {
        let (base, marker) = store(true, None);
        std::fs::write(&marker, "g2\n").unwrap();
        let e = load_generation(&base, &marker, &shipped()).unwrap_err();
        assert!(e.starts_with("filters changed, restart needed"), "{}", e);
        let _ = std::fs::remove_dir_all(&base);
    }

    // -- F-628 adopt_same_audio on a two-generation store ---------------------

    /// g3 (loaded) and g4 (current), each with the 5 filter WAVs; g4's
    /// files carry a different PEAK timestamp (as a republish does).
    /// `change` alters one file of g4.
    fn two_gens(change: Option<(&str, &str)>) -> (PathBuf, PathBuf) {
        use crate::wav_audio::tests::wav;
        static N: std::sync::atomic::AtomicU64 = std::sync::atomic::AtomicU64::new(0);
        let base = std::env::temp_dir().join(format!("gm-f628-{}-{}", std::process::id(),
            N.fetch_add(1, std::sync::atomic::Ordering::Relaxed)));
        let _ = std::fs::remove_dir_all(&base);
        for (g, ts) in [("g3", 100u32), ("g4", 200u32)] {
            std::fs::create_dir_all(base.join(g)).unwrap();
            for (i, f) in FILTER_FILES.iter().enumerate() {
                let samples = [i as f32 * 0.1, 0.5, -0.25, 1.0e-6];
                let mut bytes = wav(48_000, 1, &samples, Some(ts));
                if g == "g4" {
                    match change {
                        Some((cf, "sample")) if cf == *f => {
                            let mut s2 = samples;
                            s2[2] = -0.2500001;
                            bytes = wav(48_000, 1, &s2, Some(ts));
                        }
                        Some((cf, "rate")) if cf == *f => bytes = wav(44_100, 1, &samples, Some(ts)),
                        Some((cf, "missing")) if cf == *f => continue,
                        Some((cf, "garbage")) if cf == *f => bytes = b"not a wav".to_vec(),
                        _ => {}
                    }
                }
                std::fs::write(base.join(g).join(f), bytes).unwrap();
            }
        }
        std::os::unix::fs::symlink("g4", base.join("current")).unwrap();
        let marker = base.join("mugge-coeffs-loaded");
        std::fs::write(&marker, "g3\n").unwrap();
        (base, marker)
    }

    fn marker_of(m: &Path) -> String {
        std::fs::read_to_string(m).unwrap()
    }

    fn no_temp_files(base: &Path) {
        let left: Vec<_> = std::fs::read_dir(base).unwrap()
            .filter_map(|e| e.ok())
            .map(|e| e.file_name().to_string_lossy().to_string())
            .filter(|n| n.contains(".f628."))
            .collect();
        assert!(left.is_empty(), "temp files left: {:?}", left);
    }

    #[test]
    fn f628_same_audio_moves_the_marker() {
        let (base, marker) = two_gens(None);
        assert_eq!(adopt_same_audio(&base, &marker, true),
                   Ok(Some(("g3".to_string(), "g4".to_string()))));
        assert_eq!(marker_of(&marker), "g4\n");
        no_temp_files(&base);
        // Now loaded == current: nothing to do.
        assert_eq!(adopt_same_audio(&base, &marker, true), Ok(None));
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn f628_gate_open_keeps_the_marker() {
        let (base, marker) = two_gens(None);
        let e = adopt_same_audio(&base, &marker, false).unwrap_err();
        assert!(e.contains("gate is open"), "{}", e);
        assert_eq!(marker_of(&marker), "g3\n");
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn f628_any_difference_or_read_error_keeps_the_marker() {
        for (f, how) in [("combined_sub1_lp.wav", "sample"), ("dirac.wav", "sample"),
                         ("combined_left_hp.wav", "rate"), ("combined_sub2_lp.wav", "missing"),
                         ("combined_right_hp.wav", "garbage")] {
            let (base, marker) = two_gens(Some((f, how)));
            let e = adopt_same_audio(&base, &marker, true).unwrap_err();
            assert!(e.contains(f), "{} {}: {}", f, how, e);
            assert_eq!(marker_of(&marker), "g3\n", "{} {}", f, how);
            no_temp_files(&base);
            let _ = std::fs::remove_dir_all(&base);
        }
    }

    #[test]
    fn f628_compares_the_generation_dirs_not_current() {
        // g3 pruned: its own dir is gone, `current` (g4) is still there.
        let (base, marker) = two_gens(None);
        std::fs::remove_dir_all(base.join("g3")).unwrap();
        let e = adopt_same_audio(&base, &marker, true).unwrap_err();
        assert!(e.contains("not compared"), "{}", e);
        assert_eq!(marker_of(&marker), "g3\n");
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn f628_unknown_marker_keeps_it() {
        let (base, marker) = two_gens(None);
        std::fs::write(&marker, "garbage\n").unwrap();
        assert!(adopt_same_audio(&base, &marker, true).is_err());
        assert_eq!(marker_of(&marker), "garbage\n");
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn f628_then_g1_checks_the_new_generation() {
        // After the move, load_generation reads the marker = current.
        let (base, marker) = store(true, None);
        std::fs::write(&marker, "g2\n").unwrap();
        assert!(load_generation(&base, &marker, &shipped()).unwrap_err()
            .starts_with("filters changed, restart needed"));
        // g2 has no dir: adopt refuses, the refusal stands.
        assert!(adopt_same_audio(&base, &marker, true).is_err());
        assert_eq!(marker_of(&marker), "g2\n");
        let _ = std::fs::remove_dir_all(&base);
    }

    #[test]
    fn f628_status_check_is_read_only() {
        let (base, marker) = two_gens(None);
        assert_eq!(pending_same_audio(&base, &marker),
                   Some(("g3".to_string(), "g4".to_string())));
        assert_eq!(marker_of(&marker), "g3\n", "the status check moved the marker");
        no_temp_files(&base);
        // Different audio: nothing pending (restart needed, as today).
        let (b2, m2) = two_gens(Some(("dirac.wav", "sample")));
        assert_eq!(pending_same_audio(&b2, &m2), None);
        // loaded == current: nothing pending.
        std::fs::write(&marker, "g4\n").unwrap();
        assert_eq!(pending_same_audio(&base, &marker), None);
        let _ = std::fs::remove_dir_all(&base);
        let _ = std::fs::remove_dir_all(&b2);
    }

    #[test]
    fn f628_load_generation_as_matches_load_generation() {
        let (base, marker) = store(true, None);
        let a = load_generation(&base, &marker, &shipped()).unwrap();
        let b = load_generation_as(&base, "g3".to_string(), &shipped()).unwrap();
        assert_eq!((a.name, a.source, a.delays), (b.name, b.source, b.delays));
        let _ = std::fs::remove_dir_all(&base);
    }
}
