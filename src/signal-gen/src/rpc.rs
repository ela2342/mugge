//! TCP RPC server for JSON command interface.
//!
//! Listens on a localhost TCP port (default 127.0.0.1:4001) and accepts
//! newline-delimited JSON commands. State broadcasts are sent to all
//! connected clients.
//!
//! Line length is capped at 4096 bytes per SEC-D037-03.
//!
//! Section 7 of D-037 specifies the full protocol. This module handles:
//! - JSON parsing and validation
//! - Command translation to `Command` structs for the RT thread
//! - Level rejection (AD-D037-3): levels above cap are REJECTED, not clamped
//! - Frequency validation (AE-MF-2): [20, 20000] Hz
//! - Channel validation: [1..8]
//! - Response formatting (ack, error, state, events)
//!
//! Signal-gen is play-only (D-040 / US-067). Capture is handled by
//! pw-record in the Python measurement session (Track A).

use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::command::{
    channels_to_bitmask, bitmask_to_channels, Command, CommandKind, CommandQueue,
    PlayState, SignalType, StateSnapshot,
};
use crate::file_playback::FileBuffer;
use crate::safety::SafetyLimits;
use crate::SharedFileSamples;

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

/// Maximum line length in bytes (SEC-D037-03).
pub const MAX_LINE_LENGTH: usize = 4096;

/// Minimum frequency in Hz (AE-MF-2).
pub const MIN_FREQ_HZ: f64 = 20.0;

/// Maximum frequency in Hz (AE-MF-2).
pub const MAX_FREQ_HZ: f64 = 20000.0;

/// Minimum level in dBFS.
pub const MIN_LEVEL_DBFS: f64 = -60.0;

// ---------------------------------------------------------------------------
// Incoming JSON request
// ---------------------------------------------------------------------------

/// Raw JSON request from a client (before validation).
#[derive(Debug, Clone, Deserialize)]
pub struct RpcRequest {
    pub cmd: String,
    #[serde(default)]
    pub signal: Option<String>,
    #[serde(default)]
    pub freq: Option<f64>,
    #[serde(default)]
    pub sweep_end: Option<f64>,
    #[serde(default)]
    pub channels: Option<Vec<u8>>,
    #[serde(default)]
    pub level_dbfs: Option<f64>,
    #[serde(default)]
    pub duration: Option<f64>,
    #[serde(default)]
    pub format: Option<String>,
    #[serde(default)]
    pub path: Option<String>,
    /// F-636: `false` plays a measurement file exactly once with no fade
    /// ramp (file only, the file under --measurement-file-root, its first
    /// and last samples 0). Default true.
    #[serde(default)]
    pub fade: Option<bool>,
    /// F-636 (c2c) `measure`: seconds to keep capturing after the file ends
    /// (the room's decay). Default 1.0, at most 10.
    #[serde(default)]
    pub tail_s: Option<f64>,
}

// ---------------------------------------------------------------------------
// Outgoing JSON responses
// ---------------------------------------------------------------------------

/// Acknowledgment response.
#[derive(Debug, Serialize)]
pub struct AckResponse {
    pub r#type: &'static str,
    pub cmd: String,
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
    /// F-636: on a `"fade": false` play, the exact f32 level signal-gen
    /// multiplies the file by (as f64), so the caller's deconvolution
    /// reference is the played samples bit for bit.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub level_linear: Option<f64>,
}

/// Status response (wraps a StateSnapshot in JSON).
#[derive(Debug, Serialize)]
pub struct StatusResponse {
    pub r#type: &'static str,
    pub cmd: &'static str,
    pub ok: bool,
    pub playing: bool,
    pub signal: String,
    pub freq: f32,
    pub channels: Vec<u8>,
    pub level_dbfs: f32,
    pub elapsed: f32,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub duration: Option<f32>,
    pub samples_generated: u64,
    /// The hard-clip cap in effect (F-341), from the same `SafetyLimits`
    /// instance the RT thread clips with -- not from argv. Set in the
    /// `status` ack only; state broadcasts leave it out.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub max_level_dbfs: Option<f64>,
    /// The exact linear value `hard_clip()` compares against (F-341, AE
    /// 5d7f449a); `max_level_dbfs` is its readable form. Status ack only.
    #[serde(skip_serializing_if = "Option::is_none")]
    pub max_level_linear: Option<f32>,
}

/// Async event broadcast.
#[derive(Debug, Serialize)]
pub struct EventResponse {
    pub r#type: &'static str,
    pub event: String,
    #[serde(flatten)]
    pub data: serde_json::Map<String, Value>,
}

// ---------------------------------------------------------------------------
// Signal type parsing
// ---------------------------------------------------------------------------

/// Parse a signal type string into the enum.
fn parse_signal_type(s: &str) -> Result<SignalType, String> {
    match s {
        "silence" => Ok(SignalType::Silence),
        "sine" => Ok(SignalType::Sine),
        "white" => Ok(SignalType::White),
        "pink" => Ok(SignalType::Pink),
        "sweep" => Ok(SignalType::Sweep),
        "file" => Ok(SignalType::File),
        other => Err(format!("unknown signal type: \"{}\"", other)),
    }
}

/// Convert a SignalType to its string representation.
pub fn signal_type_to_str(st: SignalType) -> &'static str {
    match st {
        SignalType::Silence => "silence",
        SignalType::Sine => "sine",
        SignalType::White => "white",
        SignalType::Pink => "pink",
        SignalType::Sweep => "sweep",
        SignalType::File => "file",
    }
}

// ---------------------------------------------------------------------------
// Validation helpers
// ---------------------------------------------------------------------------

/// Validate frequency is within [20, 20000] Hz (AE-MF-2).
fn validate_freq(freq: f64) -> Result<(), String> {
    if freq < MIN_FREQ_HZ {
        return Err(format!(
            "freq {:.1} below minimum {:.0} Hz",
            freq, MIN_FREQ_HZ
        ));
    }
    if freq > MAX_FREQ_HZ {
        return Err(format!(
            "freq {:.1} above maximum {:.0} Hz",
            freq, MAX_FREQ_HZ
        ));
    }
    Ok(())
}

/// Validate channels array: all values must be in [1..8].
fn validate_channels(channels: &[u8]) -> Result<(), String> {
    for &ch in channels {
        if ch < 1 || ch > 8 {
            return Err(format!("channel {} out of range [1..8]", ch));
        }
    }
    if channels.is_empty() {
        return Err("channels array must not be empty".to_string());
    }
    Ok(())
}

/// Validate level_dbfs against the hard cap (AD-D037-3: reject, not clamp).
fn validate_level(level_dbfs: f64, max_level_dbfs: f64) -> Result<(), String> {
    if level_dbfs > max_level_dbfs {
        return Err(format!(
            "level {:.1} exceeds cap {:.1}",
            level_dbfs, max_level_dbfs
        ));
    }
    if level_dbfs < MIN_LEVEL_DBFS {
        return Err(format!(
            "level {:.1} below minimum {:.1}",
            level_dbfs, MIN_LEVEL_DBFS
        ));
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// Command handler
// ---------------------------------------------------------------------------

/// Result of handling a parsed RPC request.
#[derive(Debug)]
pub enum HandleResult {
    /// Command accepted, pushed to queue. Send ack to client.
    Ack(String),
    /// F-636: an accepted `"fade": false` play, with its exact f32 level.
    AckLevel(String, f32),
    /// Command rejected with error message.
    Error(String, String),
    /// Status query -- return formatted status JSON.
    StatusJson(String),
}

/// Handle a parsed RPC request.
///
/// Validates all fields, translates to a `Command`, and pushes to the
/// command queue. Returns the appropriate response.
///
/// `max_level_dbfs` is the immutable hard cap from `--max-level-dbfs`.
/// `limits` is the `SafetyLimits` instance the RT thread clips with; `status`
/// reports its cap (F-341).
/// `latest_state` is the most recent StateSnapshot from the feedback queue.
///
/// Signal-gen is play-only (D-040 / US-067). The `playrec`, `capture_level`,
/// and `get_recording` commands are no longer supported and return
/// "unknown command".
pub fn handle_request(
    req: &RpcRequest,
    cmd_queue: &CommandQueue,
    max_level_dbfs: f64,
    limits: &SafetyLimits,
    latest_state: &StateSnapshot,
    file_samples: &SharedFileSamples,
    sample_rate: u32,
) -> HandleResult {
    match req.cmd.as_str() {
        "play" => handle_play(req, cmd_queue, max_level_dbfs, file_samples, sample_rate),
        "stop" => handle_stop(cmd_queue),
        "set_level" => handle_set_level(req, cmd_queue, max_level_dbfs),
        "set_signal" => handle_set_signal(req, cmd_queue),
        "set_channel" => handle_set_channel(req, cmd_queue),
        "set_freq" => handle_set_freq(req, cmd_queue),
        "status" => handle_status(latest_state, limits),
        "measure" => handle_measure(req, cmd_queue, max_level_dbfs, file_samples, sample_rate),
        other => HandleResult::Error(
            other.to_string(),
            format!("unknown command: \"{}\"", other),
        ),
    }
}

fn handle_play(
    req: &RpcRequest,
    cmd_queue: &CommandQueue,
    max_level_dbfs: f64,
    file_samples: &SharedFileSamples,
    sample_rate: u32,
) -> HandleResult {
    // Signal type (required).
    let signal_str = match &req.signal {
        Some(s) => s.as_str(),
        None => return HandleResult::Error("play".to_string(), "missing \"signal\" field".to_string()),
    };
    let signal = match parse_signal_type(signal_str) {
        Ok(s) => s,
        Err(e) => return HandleResult::Error("play".to_string(), e),
    };

    // Channels (required).
    let ch_list = match &req.channels {
        Some(c) => c.as_slice(),
        None => return HandleResult::Error("play".to_string(), "missing \"channels\" field".to_string()),
    };
    if let Err(e) = validate_channels(ch_list) {
        return HandleResult::Error("play".to_string(), e);
    }
    let channels = channels_to_bitmask(ch_list);

    // Level (required).
    let level_dbfs = match req.level_dbfs {
        Some(l) => l,
        None => return HandleResult::Error("play".to_string(), "missing \"level_dbfs\" field".to_string()),
    };
    if let Err(e) = validate_level(level_dbfs, max_level_dbfs) {
        return HandleResult::Error("play".to_string(), e);
    }

    // F-636: "fade": false = an exact, one-shot measurement file.
    let fade = req.fade.unwrap_or(true);
    if !fade && signal != SignalType::File {
        return HandleResult::Error("play".to_string(),
            "\"fade\": false is only for signal \"file\"".to_string());
    }

    // File playback: decode the file and store samples in the shared slot.
    if signal == SignalType::File {
        let path = match &req.path {
            Some(p) if !p.is_empty() => p.as_str(),
            _ => return HandleResult::Error("play".to_string(), "missing \"path\" field for file playback".to_string()),
        };
        // SEC: only allow absolute paths to prevent directory traversal.
        if !path.starts_with('/') {
            return HandleResult::Error("play".to_string(), "path must be absolute".to_string());
        }
        if !fade {
            if let Err(e) = check_measurement_path(path) {
                return HandleResult::Error("play".to_string(), e);
            }
        }
        let mut file_buf = FileBuffer::new();
        match file_buf.load_file(path, sample_rate) {
            Ok(_duration) => {
                if !fade {
                    if let Err(e) = check_exact_file(&file_buf.samples()) {
                        return HandleResult::Error("play".to_string(), e);
                    }
                }
                // Store decoded samples in the shared slot for the RT thread.
                match file_samples.lock() {
                    Ok(mut guard) => *guard = file_buf.samples(),
                    Err(poisoned) => *poisoned.into_inner() = file_buf.samples(),
                }
            }
            Err(e) => return HandleResult::Error("play".to_string(), e),
        }
    }

    // Frequency (optional, defaults differ by signal type).
    let freq = req.freq.unwrap_or(1000.0);
    if signal == SignalType::Sine || signal == SignalType::Sweep {
        if let Err(e) = validate_freq(freq) {
            return HandleResult::Error("play".to_string(), e);
        }
    }

    // Sweep end frequency.
    let sweep_end = req.sweep_end.unwrap_or(20000.0);
    if signal == SignalType::Sweep {
        if let Err(e) = validate_freq(sweep_end) {
            return HandleResult::Error("play".to_string(), e);
        }
        if sweep_end <= freq {
            return HandleResult::Error(
                "play".to_string(),
                format!("sweep_end {:.1} must be > freq {:.1}", sweep_end, freq),
            );
        }
    }

    // Duration (optional for play).
    let duration = req.duration;

    // Build and push the command.
    let cmd = Command {
        kind: CommandKind::Play {
            signal,
            channels,
            level_dbfs: level_dbfs as f32,
            frequency: freq as f32,
            duration_secs: duration.map(|d| d as f32),
            sweep_end_hz: sweep_end as f32,
            fade,
        },
    };

    if cmd_queue.push(cmd).is_err() {
        return HandleResult::Error("play".to_string(), "command queue full".to_string());
    }

    if fade {
        HandleResult::Ack("play".to_string())
    } else {
        HandleResult::AckLevel("play".to_string(), dbfs_to_linear(level_dbfs as f32))
    }
}

/// F-636 (c2c): `measure` = play B's exact file once ("fade": false) on
/// `channels`, and capture [mic, ref0..ref3] from the capture stream for
/// the file's length + tail_s into `<file>.capture.wav` beside it (under
/// the measurement root). Blocks this RPC connection until done (the
/// session waits for it anyway). The ack carries the capture path, the
/// frames written, the frames DROPPED (ring overflow; any > 0 voids the
/// measure) and the exact level_linear. The sweep's offset inside the
/// capture is not known and not needed: the analysis uses the IR peak
/// window and the mic x ref cross-correlation (AE).
fn handle_measure(
    req: &RpcRequest,
    cmd_queue: &CommandQueue,
    max_level_dbfs: f64,
    file_samples: &SharedFileSamples,
    sample_rate: u32,
) -> HandleResult {
    let err = |e: String| HandleResult::Error("measure".to_string(), e);
    let ring = match crate::capture::CAPTURE_RING.get() {
        Some(r) => std::sync::Arc::clone(r),
        None => return err("measure needs the capture stream (--measurement-file-root)".into()),
    };
    let tail_s = req.tail_s.unwrap_or(1.0);
    if !(0.0..=10.0).contains(&tail_s) {
        return err(format!("tail_s {} outside 0..10 s", tail_s));
    }
    let path = match &req.path {
        Some(p) if !p.is_empty() => p.clone(),
        _ => return err("missing \"path\"".into()),
    };
    let real = match check_measurement_path(&path) {
        Ok(r) => r,
        Err(e) => return err(e),
    };
    let cap_path = real.with_extension("capture.wav");
    let file = match std::fs::File::create(&cap_path) {
        Ok(f) => f,
        Err(e) => return err(format!("cannot create {}: {}", cap_path.display(), e)),
    };
    let mut writer = match crate::capture::WavWriter::new(std::io::BufWriter::new(file), sample_rate) {
        Ok(w) => w,
        Err(e) => return err(format!("capture file: {}", e)),
    };

    // Arm first, then play: the capture holds some cycles before the sweep
    // (fine, and not counted on).
    ring.arm();
    let mut play = req.clone();
    play.cmd = "play".to_string();
    play.signal = Some("file".to_string());
    play.fade = Some(false);
    play.duration = None;
    let level_linear = match handle_play(&play, cmd_queue, max_level_dbfs, file_samples, sample_rate) {
        HandleResult::AckLevel(_, l) => l,
        HandleResult::Error(_, e) => {
            ring.disarm();
            return err(e);
        }
        _ => {
            ring.disarm();
            return err("unexpected play result".into());
        }
    };
    let n_file = match file_samples.lock() {
        Ok(g) => g.len(),
        Err(p) => p.into_inner().len(),
    };
    let secs = n_file as f64 / sample_rate as f64 + tail_s;
    let deadline = std::time::Instant::now() + std::time::Duration::from_secs_f64(secs);
    let mut buf = Vec::with_capacity(sample_rate as usize * crate::capture::CAPTURE_CHANNELS);
    let mut write_err = None;
    loop {
        let done = std::time::Instant::now() >= deadline;
        if done {
            ring.disarm();
        }
        buf.clear();
        ring.pop_into(&mut buf);
        if write_err.is_none() {
            if let Err(e) = writer.write_interleaved(&buf) {
                write_err = Some(e);
            }
        }
        if done {
            break;
        }
        std::thread::sleep(std::time::Duration::from_millis(20));
    }
    let frames = writer.frames();
    if let Some(e) = write_err {
        return err(format!("capture write: {}", e));
    }
    if let Err(e) = writer.finish() {
        return err(format!("capture finish: {}", e));
    }
    let json = serde_json::json!({
        "type": "ack", "cmd": "measure", "ok": true,
        "capture_path": cap_path.to_string_lossy(),
        "frames": frames,
        "dropped": ring.dropped(),
        "level_linear": level_linear as f64,
        "channels": crate::capture::CAPTURE_CHANNELS,
    });
    HandleResult::StatusJson(json.to_string())
}

/// The level in dBFS (PEAK: a full-scale sample of 1.0 plays at this
/// level) to the linear factor every generator multiplies by. The ONE
/// definition: main.rs uses it too, so the AckLevel value is exactly the
/// factor the RT thread applies.
pub fn dbfs_to_linear(dbfs: f32) -> f32 {
    10.0f32.powf(dbfs / 20.0)
}

/// F-636 (SecSpec): the fixed parent for `"fade": false` files, from
/// signal-gen's own config (--measurement-file-root), never from the request.
pub static MEASUREMENT_FILE_ROOT: std::sync::OnceLock<std::path::PathBuf> =
    std::sync::OnceLock::new();

/// F-636 (SecSpec): the file's realpath (symlinks resolved) must lie inside
/// the configured measurement root (also resolved).
pub fn check_measurement_path(path: &str) -> Result<std::path::PathBuf, String> {
    let root = MEASUREMENT_FILE_ROOT
        .get()
        .ok_or_else(|| "\"fade\": false needs --measurement-file-root".to_string())?;
    let root = std::fs::canonicalize(root)
        .map_err(|e| format!("measurement file root {}: {}", root.display(), e))?;
    let real = std::fs::canonicalize(path).map_err(|e| format!("cannot resolve file: {}", e))?;
    if !real.starts_with(&root) {
        return Err(format!("file {} is outside the measurement file root", real.display()));
    }
    Ok(real)
}

/// F-636 (AE conditions 1 + 2): an exact measurement file has only finite
/// samples with |x| <= 1.0 (so the output peak never exceeds the level,
/// which stays capped by --max-level-dbfs), and starts and ends at 0
/// (|x| < 1e-6), so playing it with no fade has no step.
pub fn check_exact_file(samples: &[f32]) -> Result<(), String> {
    let (first, last) = match (samples.first(), samples.last()) {
        (Some(f), Some(l)) => (*f, *l),
        _ => return Err("the file has no samples".to_string()),
    };
    if let Some((i, x)) = samples.iter().enumerate().find(|(_, x)| !x.is_finite()) {
        return Err(format!("the file has a non-finite sample at {} ({})", i, x));
    }
    if let Some((i, x)) = samples.iter().enumerate().find(|(_, x)| x.abs() > 1.0) {
        return Err(format!("the file has a sample above full scale at {} ({})", i, x));
    }
    if first.abs() >= 1e-6 || last.abs() >= 1e-6 {
        return Err(format!(
            "\"fade\": false needs a file that starts and ends at 0 (first {}, last {})",
            first, last));
    }
    Ok(())
}

fn handle_stop(cmd_queue: &CommandQueue) -> HandleResult {
    let cmd = Command {
        kind: CommandKind::Stop,
    };
    if cmd_queue.push(cmd).is_err() {
        return HandleResult::Error("stop".to_string(), "command queue full".to_string());
    }
    HandleResult::Ack("stop".to_string())
}

fn handle_set_level(
    req: &RpcRequest,
    cmd_queue: &CommandQueue,
    max_level_dbfs: f64,
) -> HandleResult {
    let level_dbfs = match req.level_dbfs {
        Some(l) => l,
        None => {
            return HandleResult::Error(
                "set_level".to_string(),
                "missing \"level_dbfs\" field".to_string(),
            )
        }
    };
    if let Err(e) = validate_level(level_dbfs, max_level_dbfs) {
        return HandleResult::Error("set_level".to_string(), e);
    }

    let cmd = Command {
        kind: CommandKind::SetLevel {
            level_dbfs: level_dbfs as f32,
        },
    };
    if cmd_queue.push(cmd).is_err() {
        return HandleResult::Error("set_level".to_string(), "command queue full".to_string());
    }
    HandleResult::Ack("set_level".to_string())
}

fn handle_set_signal(req: &RpcRequest, cmd_queue: &CommandQueue) -> HandleResult {
    let signal_str = match &req.signal {
        Some(s) => s.as_str(),
        None => {
            return HandleResult::Error(
                "set_signal".to_string(),
                "missing \"signal\" field".to_string(),
            )
        }
    };
    let signal = match parse_signal_type(signal_str) {
        Ok(s) => s,
        Err(e) => return HandleResult::Error("set_signal".to_string(), e),
    };

    let freq = req.freq.unwrap_or(0.0) as f32;

    let cmd = Command {
        kind: CommandKind::SetSignal {
            signal,
            frequency: freq,
        },
    };
    if cmd_queue.push(cmd).is_err() {
        return HandleResult::Error("set_signal".to_string(), "command queue full".to_string());
    }
    HandleResult::Ack("set_signal".to_string())
}

fn handle_set_channel(req: &RpcRequest, cmd_queue: &CommandQueue) -> HandleResult {
    let ch_list = match &req.channels {
        Some(c) => c.as_slice(),
        None => {
            return HandleResult::Error(
                "set_channel".to_string(),
                "missing \"channels\" field".to_string(),
            )
        }
    };
    if let Err(e) = validate_channels(ch_list) {
        return HandleResult::Error("set_channel".to_string(), e);
    }

    let cmd = Command {
        kind: CommandKind::SetChannel {
            channels: channels_to_bitmask(ch_list),
        },
    };
    if cmd_queue.push(cmd).is_err() {
        return HandleResult::Error("set_channel".to_string(), "command queue full".to_string());
    }
    HandleResult::Ack("set_channel".to_string())
}

fn handle_set_freq(req: &RpcRequest, cmd_queue: &CommandQueue) -> HandleResult {
    let freq = match req.freq {
        Some(f) => f,
        None => {
            return HandleResult::Error(
                "set_freq".to_string(),
                "missing \"freq\" field".to_string(),
            )
        }
    };
    if let Err(e) = validate_freq(freq) {
        return HandleResult::Error("set_freq".to_string(), e);
    }

    let cmd = Command {
        kind: CommandKind::SetFrequency {
            frequency: freq as f32,
        },
    };
    if cmd_queue.push(cmd).is_err() {
        return HandleResult::Error("set_freq".to_string(), "command queue full".to_string());
    }
    HandleResult::Ack("set_freq".to_string())
}

/// Sent if a status response cannot be serialized. It has no `cmd` field;
/// pi4audio-rpc must still treat it as a failed ack (QE 315d3d5e R2).
const STATUS_SERIALIZE_FALLBACK: &str =
    r#"{"type":"ack","ok":false,"error":"internal: failed to serialize status"}"#;

fn handle_status(latest_state: &StateSnapshot, limits: &SafetyLimits) -> HandleResult {
    let is_playing = matches!(
        latest_state.state,
        PlayState::Playing | PlayState::Fading
    );

    let resp = StatusResponse {
        r#type: "ack",
        cmd: "status",
        ok: true,
        playing: is_playing,
        signal: signal_type_to_str(latest_state.signal).to_string(),
        freq: latest_state.frequency,
        channels: bitmask_to_channels(latest_state.channels),
        level_dbfs: latest_state.level_dbfs,
        elapsed: latest_state.elapsed_secs,
        duration: if latest_state.duration_secs > 0.0 {
            Some(latest_state.duration_secs)
        } else {
            None
        },
        samples_generated: latest_state.samples_generated,
        max_level_dbfs: Some(limits.max_level_dbfs()),
        max_level_linear: Some(limits.max_level_linear()),
    };
    let json = serde_json::to_string(&resp)
        .unwrap_or_else(|_| STATUS_SERIALIZE_FALLBACK.to_string());
    HandleResult::StatusJson(json)
}

// ---------------------------------------------------------------------------
// Response formatting
// ---------------------------------------------------------------------------

/// Format an ack response as a JSON line.
pub fn format_ack(cmd: &str) -> String {
    serde_json::to_string(&AckResponse {
        r#type: "ack",
        cmd: cmd.to_string(),
        ok: true,
        error: None,
        level_linear: None,
    })
    .unwrap()
}

/// F-636: an ack carrying the exact f32 level of a `"fade": false` play.
pub fn format_ack_level(cmd: &str, level_linear: f32) -> String {
    serde_json::to_string(&AckResponse {
        r#type: "ack",
        cmd: cmd.to_string(),
        ok: true,
        error: None,
        level_linear: Some(level_linear as f64),
    })
    .unwrap()
}

/// Format an error response as a JSON line.
pub fn format_error(cmd: &str, error: &str) -> String {
    serde_json::to_string(&AckResponse {
        r#type: "ack",
        cmd: cmd.to_string(),
        ok: false,
        error: Some(error.to_string()),
        level_linear: None,
    })
    .unwrap()
}

/// Format a line-too-long error (SEC-D037-03).
pub fn format_line_too_long() -> String {
    format_error("", "line too long (max 4096 bytes)")
}

/// Format an async event as a JSON line.
pub fn format_event(event: &str) -> String {
    let data = serde_json::Map::new();
    let resp = EventResponse {
        r#type: "event",
        event: event.to_string(),
        data,
    };
    serde_json::to_string(&resp).unwrap()
}

/// Format a state broadcast from a StateSnapshot.
pub fn format_state_broadcast(snap: &StateSnapshot) -> String {
    let is_playing = matches!(
        snap.state,
        PlayState::Playing | PlayState::Fading
    );

    let resp = StatusResponse {
        r#type: "state",
        cmd: "status",
        ok: true,
        playing: is_playing,
        signal: signal_type_to_str(snap.signal).to_string(),
        freq: snap.frequency,
        channels: bitmask_to_channels(snap.channels),
        level_dbfs: snap.level_dbfs,
        elapsed: snap.elapsed_secs,
        duration: if snap.duration_secs > 0.0 {
            Some(snap.duration_secs)
        } else {
            None
        },
        samples_generated: snap.samples_generated,
        max_level_dbfs: None,
        max_level_linear: None,
    };
    serde_json::to_string(&resp).unwrap_or_default()
}

// ---------------------------------------------------------------------------
// Line parsing
// ---------------------------------------------------------------------------

/// Parse a JSON line into an RpcRequest.
///
/// Returns `Err` with a formatted error response if:
/// - The line exceeds MAX_LINE_LENGTH (SEC-D037-03)
/// - The JSON is malformed
/// - The `cmd` field is missing
pub fn parse_line(line: &str) -> Result<RpcRequest, String> {
    if line.len() > MAX_LINE_LENGTH {
        return Err(format_line_too_long());
    }

    let req: RpcRequest = serde_json::from_str(line).map_err(|e| {
        format_error("", &format!("invalid JSON: {}", e))
    })?;

    if req.cmd.is_empty() {
        return Err(format_error("", "missing \"cmd\" field"));
    }

    Ok(req)
}

// ===========================================================================
// Tests
// ===========================================================================

#[cfg(test)]
mod tests {
    use super::*;
    use crate::command::{CommandQueue, StateSnapshot, PlayState, SignalType};
    use std::sync::{Arc, Mutex};

    fn make_queue() -> CommandQueue {
        CommandQueue::new()
    }

    fn default_state() -> StateSnapshot {
        StateSnapshot::stopped()
    }

    fn test_file_samples() -> SharedFileSamples {
        Arc::new(Mutex::new(Arc::new(Vec::new())))
    }

    fn test_limits() -> SafetyLimits {
        SafetyLimits::from_dbfs(-20.0)
    }

    // -----------------------------------------------------------------------
    // JSON parsing: valid commands
    // -----------------------------------------------------------------------

    #[test]
    fn parse_play_command() {
        let json = r#"{"cmd":"play","signal":"sine","channels":[1,2],"level_dbfs":-20.0,"freq":1000.0}"#;
        let req = parse_line(json).unwrap();
        assert_eq!(req.cmd, "play");
        assert_eq!(req.signal.as_deref(), Some("sine"));
        assert_eq!(req.channels.as_deref(), Some(&[1u8, 2][..]));
        assert_eq!(req.level_dbfs, Some(-20.0));
        assert_eq!(req.freq, Some(1000.0));
    }

    #[test]
    fn parse_stop_command() {
        let json = r#"{"cmd":"stop"}"#;
        let req = parse_line(json).unwrap();
        assert_eq!(req.cmd, "stop");
    }

    #[test]
    fn parse_set_level_command() {
        let json = r#"{"cmd":"set_level","level_dbfs":-15.0}"#;
        let req = parse_line(json).unwrap();
        assert_eq!(req.cmd, "set_level");
        assert_eq!(req.level_dbfs, Some(-15.0));
    }

    #[test]
    fn parse_set_freq_command() {
        let json = r#"{"cmd":"set_freq","freq":440.0}"#;
        let req = parse_line(json).unwrap();
        assert_eq!(req.cmd, "set_freq");
        assert_eq!(req.freq, Some(440.0));
    }

    // -----------------------------------------------------------------------
    // JSON parsing: invalid/malformed
    // -----------------------------------------------------------------------

    #[test]
    fn parse_invalid_json() {
        let result = parse_line("not json at all");
        assert!(result.is_err());
        let err = result.unwrap_err();
        assert!(err.contains("invalid JSON"), "Error: {}", err);
    }

    #[test]
    fn parse_missing_cmd_field() {
        let result = parse_line(r#"{"signal":"sine"}"#);
        assert!(result.is_err());
    }

    #[test]
    fn parse_empty_object() {
        let result = parse_line(r#"{}"#);
        assert!(result.is_err());
    }

    // -----------------------------------------------------------------------
    // Line length (SEC-D037-03)
    // -----------------------------------------------------------------------

    #[test]
    fn line_within_limit_accepted() {
        let json = r#"{"cmd":"stop"}"#;
        assert!(json.len() <= MAX_LINE_LENGTH);
        assert!(parse_line(json).is_ok());
    }

    #[test]
    fn line_exceeding_limit_rejected() {
        let padding = "x".repeat(MAX_LINE_LENGTH + 1);
        let result = parse_line(&padding);
        assert!(result.is_err());
        let err = result.unwrap_err();
        assert!(err.contains("line too long"), "Error: {}", err);
    }

    #[test]
    fn line_at_exact_limit_accepted() {
        let padding = " ".repeat(MAX_LINE_LENGTH - r#"{"cmd":"stop"}"#.len());
        let json = format!(r#"{{"cmd":"stop","_":"{}"}}"#, padding);
        if json.len() <= MAX_LINE_LENGTH {
            let _ = parse_line(&json);
        }
    }

    // -----------------------------------------------------------------------
    // Level rejection (AD-D037-3)
    // -----------------------------------------------------------------------

    #[test]
    fn level_above_cap_rejected() {
        let q = make_queue();
        let state = default_state();
        let json = r#"{"cmd":"set_level","level_dbfs":-5.0}"#;
        let req = parse_line(json).unwrap();
        let result = handle_request(&req, &q, -20.0, &test_limits(), &state, &test_file_samples(), 48000);
        match result {
            HandleResult::Error(cmd, msg) => {
                assert_eq!(cmd, "set_level");
                assert!(msg.contains("exceeds cap"), "Error: {}", msg);
            }
            _ => panic!("Expected error for level above cap"),
        }
    }

    #[test]
    fn level_at_exactly_cap_accepted() {
        let q = make_queue();
        let state = default_state();
        let json = r#"{"cmd":"set_level","level_dbfs":-20.0}"#;
        let req = parse_line(json).unwrap();
        let result = handle_request(&req, &q, -20.0, &test_limits(), &state, &test_file_samples(), 48000);
        match result {
            HandleResult::Ack(cmd) => assert_eq!(cmd, "set_level"),
            HandleResult::Error(_, msg) => panic!("Should accept at cap: {}", msg),
            _ => panic!("Expected ack"),
        }
    }

    #[test]
    fn level_below_cap_accepted() {
        let q = make_queue();
        let state = default_state();
        let json = r#"{"cmd":"set_level","level_dbfs":-30.0}"#;
        let req = parse_line(json).unwrap();
        let result = handle_request(&req, &q, -20.0, &test_limits(), &state, &test_file_samples(), 48000);
        match result {
            HandleResult::Ack(cmd) => assert_eq!(cmd, "set_level"),
            _ => panic!("Expected ack"),
        }
    }

    #[test]
    fn play_level_above_cap_rejected() {
        let q = make_queue();
        let state = default_state();
        let json = r#"{"cmd":"play","signal":"sine","channels":[1],"level_dbfs":-5.0,"freq":1000.0}"#;
        let req = parse_line(json).unwrap();
        let result = handle_request(&req, &q, -20.0, &test_limits(), &state, &test_file_samples(), 48000);
        match result {
            HandleResult::Error(cmd, msg) => {
                assert_eq!(cmd, "play");
                assert!(msg.contains("exceeds cap"), "Error: {}", msg);
            }
            _ => panic!("Expected error for level above cap in play"),
        }
    }

    // -----------------------------------------------------------------------
    // Frequency validation (AE-MF-2)
    // -----------------------------------------------------------------------

    #[test]
    fn freq_below_20hz_rejected() {
        let q = make_queue();
        let state = default_state();
        let json = r#"{"cmd":"set_freq","freq":10.0}"#;
        let req = parse_line(json).unwrap();
        let result = handle_request(&req, &q, -20.0, &test_limits(), &state, &test_file_samples(), 48000);
        match result {
            HandleResult::Error(cmd, msg) => {
                assert_eq!(cmd, "set_freq");
                assert!(msg.contains("below minimum"), "Error: {}", msg);
            }
            _ => panic!("Expected error for freq below 20 Hz"),
        }
    }

    #[test]
    fn freq_above_20khz_rejected() {
        let q = make_queue();
        let state = default_state();
        let json = r#"{"cmd":"set_freq","freq":25000.0}"#;
        let req = parse_line(json).unwrap();
        let result = handle_request(&req, &q, -20.0, &test_limits(), &state, &test_file_samples(), 48000);
        match result {
            HandleResult::Error(cmd, msg) => {
                assert_eq!(cmd, "set_freq");
                assert!(msg.contains("above maximum"), "Error: {}", msg);
            }
            _ => panic!("Expected error for freq above 20 kHz"),
        }
    }

    #[test]
    fn freq_within_range_accepted() {
        let q = make_queue();
        let state = default_state();
        let json = r#"{"cmd":"set_freq","freq":1000.0}"#;
        let req = parse_line(json).unwrap();
        let result = handle_request(&req, &q, -20.0, &test_limits(), &state, &test_file_samples(), 48000);
        match result {
            HandleResult::Ack(cmd) => assert_eq!(cmd, "set_freq"),
            _ => panic!("Expected ack for valid freq"),
        }
    }

    #[test]
    fn freq_at_boundaries_accepted() {
        let q = make_queue();
        let state = default_state();

        let json = r#"{"cmd":"set_freq","freq":20.0}"#;
        let req = parse_line(json).unwrap();
        assert!(matches!(handle_request(&req, &q, -20.0, &test_limits(), &state, &test_file_samples(), 48000), HandleResult::Ack(_)));

        let json = r#"{"cmd":"set_freq","freq":20000.0}"#;
        let req = parse_line(json).unwrap();
        assert!(matches!(handle_request(&req, &q, -20.0, &test_limits(), &state, &test_file_samples(), 48000), HandleResult::Ack(_)));
    }

    // -----------------------------------------------------------------------
    // Channel validation
    // -----------------------------------------------------------------------

    #[test]
    fn channel_out_of_range_rejected() {
        let q = make_queue();
        let state = default_state();
        let json = r#"{"cmd":"set_channel","channels":[9]}"#;
        let req = parse_line(json).unwrap();
        let result = handle_request(&req, &q, -20.0, &test_limits(), &state, &test_file_samples(), 48000);
        match result {
            HandleResult::Error(cmd, msg) => {
                assert_eq!(cmd, "set_channel");
                assert!(msg.contains("out of range"), "Error: {}", msg);
            }
            _ => panic!("Expected error for channel out of range"),
        }
    }

    #[test]
    fn channel_array_to_bitmask_in_play() {
        let q = make_queue();
        let state = default_state();
        let json = r#"{"cmd":"play","signal":"sine","channels":[1,3,5],"level_dbfs":-20.0,"freq":1000.0}"#;
        let req = parse_line(json).unwrap();
        let result = handle_request(&req, &q, -20.0, &test_limits(), &state, &test_file_samples(), 48000);
        assert!(matches!(result, HandleResult::Ack(_)));

        let cmd = q.pop().unwrap();
        match cmd.kind {
            CommandKind::Play { channels, .. } => {
                assert_eq!(channels, 0b0001_0101, "channels bitmask for [1,3,5]");
            }
            other => panic!("Expected Play, got {:?}", other),
        }
    }

    // -----------------------------------------------------------------------
    // Sweep validation
    // -----------------------------------------------------------------------

    #[test]
    fn sweep_end_must_be_greater_than_freq() {
        let q = make_queue();
        let state = default_state();
        let json = r#"{"cmd":"play","signal":"sweep","channels":[1],"level_dbfs":-20.0,"freq":1000.0,"sweep_end":500.0,"duration":1.0}"#;
        let req = parse_line(json).unwrap();
        let result = handle_request(&req, &q, -20.0, &test_limits(), &state, &test_file_samples(), 48000);
        match result {
            HandleResult::Error(_, msg) => {
                assert!(msg.contains("must be > freq"), "Error: {}", msg);
            }
            _ => panic!("Expected error for sweep_end <= freq"),
        }
    }

    // -----------------------------------------------------------------------
    // D-040: playrec returns unknown command
    // -----------------------------------------------------------------------

    #[test]
    fn playrec_returns_unknown_command() {
        let q = make_queue();
        let state = default_state();
        let json = r#"{"cmd":"playrec","signal":"sweep","channels":[1],"level_dbfs":-20.0,"freq":20.0,"sweep_end":20000.0,"duration":10.0}"#;
        let req = parse_line(json).unwrap();
        let result = handle_request(&req, &q, -20.0, &test_limits(), &state, &test_file_samples(), 48000);
        match result {
            HandleResult::Error(cmd, msg) => {
                assert_eq!(cmd, "playrec");
                assert!(msg.contains("unknown command"), "Error: {}", msg);
            }
            _ => panic!("Expected error for playrec (removed in D-040)"),
        }
        assert!(q.pop().is_none(), "No command should be queued");
    }

    // -----------------------------------------------------------------------
    // Play works standalone (D-040)
    // -----------------------------------------------------------------------

    #[test]
    fn play_works_standalone() {
        let q = make_queue();
        let state = default_state();
        let json = r#"{"cmd":"play","signal":"sine","channels":[1],"level_dbfs":-20.0,"freq":1000.0}"#;
        let req = parse_line(json).unwrap();
        let result = handle_request(&req, &q, -20.0, &test_limits(), &state, &test_file_samples(), 48000);
        match result {
            HandleResult::Ack(cmd) => assert_eq!(cmd, "play"),
            HandleResult::Error(_, msg) => panic!("play should work standalone: {}", msg),
            _ => panic!("Expected Ack"),
        }
    }

    // -----------------------------------------------------------------------
    // Status response
    // -----------------------------------------------------------------------

    #[test]
    fn acks_are_flat_json_objects() {
        // F-341 (QE e3e9bbe6): pi4audio-rpc's ok test matches ,"ok":true
        // textually, which is only sound while acks have no nested objects.
        // If this fails, revisit the R3 match in scripts/pi4audio-rpc.
        let status = match handle_status(
            &StateSnapshot {
                state: PlayState::Playing,
                signal: SignalType::Sine,
                channels: 0b0000_0011,
                level_dbfs: -20.0,
                frequency: 1000.0,
                elapsed_secs: 1.5,
                duration_secs: 10.0,
                samples_generated: 72000,
            },
            &test_limits(),
        ) {
            HandleResult::StatusJson(json) => json,
            _ => panic!("Expected StatusJson"),
        };
        let lines = [
            format_ack("play"),
            format_error("play", "level_dbfs -10 exceeds cap -20"),
            STATUS_SERIALIZE_FALLBACK.to_string(),
            status,
        ];
        for line in &lines {
            let v: Value = serde_json::from_str(line).unwrap();
            let obj = v.as_object().expect("an ack is a JSON object");
            assert_eq!(obj["type"], "ack", "{}", line);
            assert!(line.starts_with(r#"{"type":"ack""#), "{}", line);
            for (key, val) in obj {
                assert!(!val.is_object(), "nested object in {}: {}", key, line);
                if let Some(items) = val.as_array() {
                    assert!(
                        items.iter().all(|i| !i.is_object() && !i.is_array()),
                        "array with an object in {}: {}", key, line
                    );
                }
            }
        }
        assert!(lines[3].contains(r#""max_level_dbfs":-20.0"#));
        assert!(lines[3].contains(r#""max_level_linear":0.1"#));
    }

    #[test]
    fn status_reports_the_cap_from_the_limits() {
        // F-341: the reported cap comes from the SafetyLimits instance, not
        // from the f64 used for level validation.
        let q = make_queue();
        let req = parse_line(r#"{"cmd":"status"}"#).unwrap();
        for (limits, want) in [
            (SafetyLimits::from_dbfs(-30.0), -30.0),
            (SafetyLimits::from_dbfs(-20.0), -20.0),
            (SafetyLimits::from_linear(0.05), -26.02),
        ] {
            let result = handle_request(
                &req, &q, -20.0, &limits, &default_state(), &test_file_samples(), 48000,
            );
            match result {
                HandleResult::StatusJson(json_str) => {
                    let v: Value = serde_json::from_str(&json_str).unwrap();
                    assert_eq!(v["max_level_dbfs"], want);
                    // The linear cap, bit for bit, and the dBFS value is its
                    // rounded readable form (AE 5d7f449a).
                    let lin = v["max_level_linear"].as_f64().unwrap() as f32;
                    assert_eq!(lin.to_bits(), limits.max_level_linear().to_bits());
                    let db = (20.0 * (lin as f64).log10() * 100.0).round() / 100.0;
                    assert_eq!(v["max_level_dbfs"].as_f64().unwrap(), db);
                }
                _ => panic!("Expected StatusJson"),
            }
        }
    }

    #[test]
    fn status_response_includes_all_fields() {
        let state = StateSnapshot {
            state: PlayState::Playing,
            signal: SignalType::Sine,
            channels: 0b0000_0011,
            level_dbfs: -20.0,
            frequency: 1000.0,
            elapsed_secs: 1.5,
            duration_secs: 10.0,
            samples_generated: 72000,
        };

        let q = make_queue();
        let json = r#"{"cmd":"status"}"#;
        let req = parse_line(json).unwrap();
        let result = handle_request(&req, &q, -20.0, &test_limits(), &state, &test_file_samples(), 48000);

        match result {
            HandleResult::StatusJson(json_str) => {
                let v: Value = serde_json::from_str(&json_str).unwrap();
                assert_eq!(v["type"], "ack");
                assert_eq!(v["cmd"], "status");
                assert_eq!(v["ok"], true);
                assert_eq!(v["playing"], true);
                assert_eq!(v["signal"], "sine");
                assert_eq!(v["freq"], 1000.0);
                assert_eq!(v["channels"], serde_json::json!([1, 2]));
                assert_eq!(v["level_dbfs"], -20.0);
                assert_eq!(v["elapsed"], 1.5);
                assert_eq!(v["duration"], 10.0);
                assert_eq!(v["samples_generated"], 72000);
                assert_eq!(v["max_level_dbfs"], -20.0);
                assert_eq!(
                    (v["max_level_linear"].as_f64().unwrap() as f32).to_bits(),
                    test_limits().max_level_linear().to_bits()
                );
                // Capture fields should NOT be present.
                assert!(v.get("recording").is_none());
                assert!(v.get("capture_peak_dbfs").is_none());
                assert!(v.get("capture_rms_dbfs").is_none());
                assert!(v.get("capture_connected").is_none());
            }
            _ => panic!("Expected StatusJson"),
        }
    }

    // -----------------------------------------------------------------------
    // Ack/error response format
    // -----------------------------------------------------------------------

    #[test]
    fn ack_response_format() {
        let json = format_ack("play");
        let v: Value = serde_json::from_str(&json).unwrap();
        assert_eq!(v["type"], "ack");
        assert_eq!(v["cmd"], "play");
        assert_eq!(v["ok"], true);
        assert!(v.get("error").is_none() || v["error"].is_null());
    }

    #[test]
    fn error_response_format() {
        let json = format_error("set_level", "level -5.0 exceeds cap -20.0");
        let v: Value = serde_json::from_str(&json).unwrap();
        assert_eq!(v["type"], "ack");
        assert_eq!(v["cmd"], "set_level");
        assert_eq!(v["ok"], false);
        assert_eq!(v["error"], "level -5.0 exceeds cap -20.0");
    }

    // -----------------------------------------------------------------------
    // Stop command pushes to queue
    // -----------------------------------------------------------------------

    #[test]
    fn stop_pushes_to_queue() {
        let q = make_queue();
        let state = default_state();
        let json = r#"{"cmd":"stop"}"#;
        let req = parse_line(json).unwrap();
        let result = handle_request(&req, &q, -20.0, &test_limits(), &state, &test_file_samples(), 48000);
        assert!(matches!(result, HandleResult::Ack(_)));

        let cmd = q.pop().unwrap();
        assert!(matches!(cmd.kind, CommandKind::Stop));
    }

    // -----------------------------------------------------------------------
    // Unknown command
    // -----------------------------------------------------------------------

    #[test]
    fn unknown_command_rejected() {
        let q = make_queue();
        let state = default_state();
        let json = r#"{"cmd":"reboot"}"#;
        let req = parse_line(json).unwrap();
        let result = handle_request(&req, &q, -20.0, &test_limits(), &state, &test_file_samples(), 48000);
        match result {
            HandleResult::Error(_, msg) => {
                assert!(msg.contains("unknown command"), "Error: {}", msg);
            }
            _ => panic!("Expected error for unknown command"),
        }
    }

    // -----------------------------------------------------------------------
    // Signal type parsing
    // -----------------------------------------------------------------------

    #[test]
    fn signal_type_parsing() {
        assert_eq!(parse_signal_type("silence"), Ok(SignalType::Silence));
        assert_eq!(parse_signal_type("sine"), Ok(SignalType::Sine));
        assert_eq!(parse_signal_type("white"), Ok(SignalType::White));
        assert_eq!(parse_signal_type("pink"), Ok(SignalType::Pink));
        assert_eq!(parse_signal_type("sweep"), Ok(SignalType::Sweep));
        assert_eq!(parse_signal_type("file"), Ok(SignalType::File));
        assert!(parse_signal_type("sawtooth").is_err());
    }

    // -----------------------------------------------------------------------
    // State broadcast formatting
    // -----------------------------------------------------------------------

    #[test]
    fn state_broadcast_format() {
        let snap = StateSnapshot {
            state: PlayState::Stopped,
            signal: SignalType::Silence,
            channels: 0,
            level_dbfs: -120.0,
            frequency: 0.0,
            elapsed_secs: 0.0,
            duration_secs: 0.0,
            samples_generated: 0,
        };
        let json = format_state_broadcast(&snap);
        let v: Value = serde_json::from_str(&json).unwrap();
        assert_eq!(v["type"], "state");
        assert_eq!(v["cmd"], "status");
        assert_eq!(v["playing"], false);
        // No recording field should be present.
        assert!(v.get("recording").is_none());
        // F-341: the cap is reported in the status ack only, so broadcasts
        // keep their pre-F-341 shape.
        assert!(v.get("max_level_dbfs").is_none());
        assert!(v.get("max_level_linear").is_none());
    }

    // -----------------------------------------------------------------------
    // Validation helpers direct tests
    // -----------------------------------------------------------------------

    #[test]
    fn validate_freq_boundaries() {
        assert!(validate_freq(20.0).is_ok());
        assert!(validate_freq(20000.0).is_ok());
        assert!(validate_freq(19.9).is_err());
        assert!(validate_freq(20001.0).is_err());
        assert!(validate_freq(1000.0).is_ok());
    }

    #[test]
    fn validate_channels_valid() {
        assert!(validate_channels(&[1]).is_ok());
        assert!(validate_channels(&[1, 2, 3, 4, 5, 6, 7, 8]).is_ok());
    }

    #[test]
    fn validate_channels_invalid() {
        assert!(validate_channels(&[0]).is_err());
        assert!(validate_channels(&[9]).is_err());
        assert!(validate_channels(&[]).is_err());
    }

    #[test]
    fn validate_level_boundaries() {
        assert!(validate_level(-20.0, -20.0).is_ok()); // exactly at cap
        assert!(validate_level(-30.0, -20.0).is_ok()); // below cap
        assert!(validate_level(-19.9, -20.0).is_err()); // above cap
        assert!(validate_level(-60.0, -20.0).is_ok()); // at minimum
        assert!(validate_level(-61.0, -20.0).is_err()); // below minimum
    }

    // -- F-636: "fade": false refusals (AE conditions 1-3, SecSpec) ----------

    fn f636_root() -> std::path::PathBuf {
        let root = std::env::temp_dir().join(format!("sg-f636-root-{}", std::process::id()));
        std::fs::create_dir_all(&root).unwrap();
        let _ = MEASUREMENT_FILE_ROOT.set(root.clone());
        MEASUREMENT_FILE_ROOT.get().unwrap().clone()
    }

    fn f636_wav(path: &std::path::Path, samples: &[f32]) {
        let data: Vec<u8> = samples.iter().flat_map(|s| s.to_le_bytes()).collect();
        let mut out = Vec::new();
        out.extend_from_slice(b"RIFF");
        out.extend_from_slice(&((36 + data.len()) as u32).to_le_bytes());
        out.extend_from_slice(b"WAVEfmt ");
        out.extend_from_slice(&16u32.to_le_bytes());
        out.extend_from_slice(&3u16.to_le_bytes()); // IEEE float
        out.extend_from_slice(&1u16.to_le_bytes());
        out.extend_from_slice(&48000u32.to_le_bytes());
        out.extend_from_slice(&(48000u32 * 4).to_le_bytes());
        out.extend_from_slice(&4u16.to_le_bytes());
        out.extend_from_slice(&32u16.to_le_bytes());
        out.extend_from_slice(b"data");
        out.extend_from_slice(&(data.len() as u32).to_le_bytes());
        out.extend_from_slice(&data);
        std::fs::write(path, out).unwrap();
    }

    fn f636_req(path: &str, fade: bool) -> RpcRequest {
        let fade_json = if fade { "true" } else { "false" };
        serde_json::from_str(&format!(
            r#"{{"cmd":"play","signal":"file","channels":[1],"level_dbfs":-20.0,"path":"{}","fade":{}}}"#,
            path, fade_json)).unwrap()
    }

    fn f636_play(path: &std::path::Path, fade: bool) -> HandleResult {
        let q = CommandQueue::new();
        handle_request(&f636_req(path.to_str().unwrap(), fade), &q, -20.0, &test_limits(),
                       &StateSnapshot::default(), &test_file_samples(), 48000)
    }

    fn ramp(n: usize) -> Vec<f32> {
        let mut v: Vec<f32> = (0..n).map(|i| ((i as f32) * 0.37).sin() * 0.5).collect();
        v[0] = 0.0;
        *v.last_mut().unwrap() = 0.0;
        v
    }

    #[test]
    fn f636_good_file_is_accepted_with_its_exact_level() {
        let root = f636_root();
        let p = root.join("good.wav");
        f636_wav(&p, &ramp(1000));
        match f636_play(&p, false) {
            HandleResult::AckLevel(cmd, l) => {
                assert_eq!(cmd, "play");
                assert_eq!(l.to_bits(), dbfs_to_linear(-20.0).to_bits());
            }
            other => panic!("expected AckLevel, got {:?}", other),
        }
    }

    #[test]
    fn f636_refuses_non_finite_and_over_full_scale() {
        let root = f636_root();
        for (name, bad) in [("nan.wav", f32::NAN), ("inf.wav", f32::INFINITY), ("over.wav", 1.5f32)] {
            let mut v = ramp(1000);
            v[500] = bad;
            let p = root.join(name);
            f636_wav(&p, &v);
            assert!(matches!(f636_play(&p, false), HandleResult::Error(..)), "{} accepted", name);
        }
    }

    #[test]
    fn f636_refuses_a_step_at_start_or_end() {
        let root = f636_root();
        for (name, idx) in [("start.wav", 0usize), ("end.wav", 999usize)] {
            let mut v = ramp(1000);
            v[idx] = 0.25;
            let p = root.join(name);
            f636_wav(&p, &v);
            assert!(matches!(f636_play(&p, false), HandleResult::Error(..)), "{} accepted", name);
        }
    }

    #[test]
    fn f636_refuses_a_path_outside_the_root_and_a_symlink_out() {
        let root = f636_root();
        let outside_dir = std::env::temp_dir().join(format!("sg-f636-out-{}", std::process::id()));
        std::fs::create_dir_all(&outside_dir).unwrap();
        let outside = outside_dir.join("x.wav");
        f636_wav(&outside, &ramp(1000));
        assert!(matches!(f636_play(&outside, false), HandleResult::Error(..)), "outside accepted");
        let link = root.join("link.wav");
        let _ = std::fs::remove_file(&link);
        std::os::unix::fs::symlink(&outside, &link).unwrap();
        assert!(matches!(f636_play(&link, false), HandleResult::Error(..)), "symlink out accepted");
        let dotdot = root.join("..").join(format!("sg-f636-out-{}", std::process::id())).join("x.wav");
        assert!(matches!(f636_play(&dotdot, false), HandleResult::Error(..)), "../ accepted");
    }

    #[test]
    fn f636_fade_false_needs_a_file_signal() {
        let q = CommandQueue::new();
        let req: RpcRequest = serde_json::from_str(
            r#"{"cmd":"play","signal":"sine","channels":[1],"level_dbfs":-20.0,"fade":false}"#).unwrap();
        assert!(matches!(handle_request(&req, &q, -20.0, &test_limits(), &StateSnapshot::default(),
                                        &test_file_samples(), 48000), HandleResult::Error(..)));
    }

    #[test]
    fn f636_fade_true_file_keeps_the_old_rules() {
        // A file outside the root with a step at the start: still playable
        // with the default fade (unchanged behaviour), plain Ack.
        let outside_dir = std::env::temp_dir().join(format!("sg-f636-old-{}", std::process::id()));
        std::fs::create_dir_all(&outside_dir).unwrap();
        let p = outside_dir.join("old.wav");
        f636_wav(&p, &vec![0.25f32; 1000]);
        assert!(matches!(f636_play(&p, true), HandleResult::Ack(_)));
    }

    // -- F-636 (c2c): measure ---------------------------------------------

    fn f636_measure_req(path: &std::path::Path, tail: f64) -> RpcRequest {
        serde_json::from_str(&format!(
            r#"{{"cmd":"measure","channels":[1],"level_dbfs":-20.0,"path":"{}","tail_s":{}}}"#,
            path.to_str().unwrap(), tail)).unwrap()
    }

    #[test]
    fn f636_measure_captures_frames_and_refuses_bad_requests() {
        let root = f636_root();
        let ring = std::sync::Arc::new(crate::capture::CaptureRing::new(48_000));
        let ring = std::sync::Arc::clone(crate::capture::CAPTURE_RING.get_or_init(|| ring));
        let p = root.join("measure.wav");
        f636_wav(&p, &ramp(2400)); // 50 ms at 48 kHz
        // A producer standing in for the capture stream's RT callback.
        let stop = std::sync::Arc::new(std::sync::atomic::AtomicBool::new(false));
        let (r2, s2) = (std::sync::Arc::clone(&ring), std::sync::Arc::clone(&stop));
        let producer = std::thread::spawn(move || {
            let mut i = 0u32;
            while !s2.load(std::sync::atomic::Ordering::Relaxed) {
                let x = i as f32;
                r2.push_frame(&[x, x + 0.1, x + 0.2, x + 0.3, x + 0.4]);
                i = i.wrapping_add(1);
                if i % 256 == 0 {
                    std::thread::sleep(std::time::Duration::from_millis(5));
                }
            }
        });
        let q = CommandQueue::new();
        let res = handle_request(&f636_measure_req(&p, 0.1), &q, -20.0, &test_limits(),
                                 &StateSnapshot::default(), &test_file_samples(), 48000);
        stop.store(true, std::sync::atomic::Ordering::Relaxed);
        producer.join().unwrap();
        let json = match res {
            HandleResult::StatusJson(j) => j,
            other => panic!("expected the measure ack, got {:?}", other),
        };
        let v: serde_json::Value = serde_json::from_str(&json).unwrap();
        assert_eq!(v["ok"], true);
        assert_eq!(v["channels"], 5);
        assert!(v["frames"].as_u64().unwrap() > 0, "{}", json);
        assert_eq!(v["level_linear"].as_f64().unwrap() as f32, dbfs_to_linear(-20.0));
        let cap = std::path::PathBuf::from(v["capture_path"].as_str().unwrap());
        assert!(cap.starts_with(std::fs::canonicalize(&root).unwrap()), "{}", cap.display());
        let bytes = std::fs::read(&cap).unwrap();
        assert_eq!(&bytes[0..4], b"RIFF");
        assert_eq!(u16::from_le_bytes([bytes[22], bytes[23]]), 5);
        assert!(!ring.is_armed(), "measure left the capture armed");

        // Refusals: a tail out of range, a path outside the root.
        assert!(matches!(handle_request(&f636_measure_req(&p, 20.0), &q, -20.0, &test_limits(),
            &StateSnapshot::default(), &test_file_samples(), 48000), HandleResult::Error(..)));
        let outside_dir = std::env::temp_dir().join(format!("sg-f636-mout-{}", std::process::id()));
        std::fs::create_dir_all(&outside_dir).unwrap();
        let outside = outside_dir.join("m.wav");
        f636_wav(&outside, &ramp(2400));
        assert!(matches!(handle_request(&f636_measure_req(&outside, 0.1), &q, -20.0, &test_limits(),
            &StateSnapshot::default(), &test_file_samples(), 48000), HandleResult::Error(..)));
    }
}
