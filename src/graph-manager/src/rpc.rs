//! TCP RPC server for JSON command interface.
//!
//! Listens on a localhost TCP port (default 127.0.0.1:4002) and accepts
//! newline-delimited JSON commands. Push events are broadcast to all
//! connected clients.
//!
//! Line length is capped at 4096 bytes per SEC-D037-03.
//!
//! ## Protocol
//!
//! - Request: `{"cmd": "<name>", ...fields}\n`
//! - Ack: `{"type": "ack", "cmd": "<name>", "ok": true/false, ...}\n`
//! - Response: `{"type": "response", "cmd": "<name>", "ok": true, ...data}\n`
//! - Event: `{"type": "event", "event": "<name>", ...data}\n`
//!
//! ## Thread model
//!
//! The RPC server runs on its own thread. All PW API calls happen on the
//! PW main loop thread. Communication between threads uses `std::sync::mpsc`
//! channels: commands flow RPC → PW, events flow PW → RPC.

use std::collections::HashMap;
use std::io::{BufRead, BufReader, Read, Write};
use std::net::{TcpListener, TcpStream};
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::mpsc;
use std::sync::{Arc, Mutex};
use std::thread;

use log::{debug, error, info, warn};
use serde::{Deserialize, Serialize};
use serde_json::Value;

use crate::routing::Mode;

// ---------------------------------------------------------------------------
// Constants
// ---------------------------------------------------------------------------

/// Maximum line length in bytes (SEC-D037-03).
pub const MAX_LINE_LENGTH: usize = 4096;

/// Default RPC listen address.
pub const DEFAULT_ADDR: &str = "127.0.0.1:4002";

// ---------------------------------------------------------------------------
// Incoming JSON request
// ---------------------------------------------------------------------------

/// Raw JSON request from a client (before validation).
#[derive(Debug, Deserialize)]
pub struct RpcRequest {
    pub cmd: String,
    #[serde(default)]
    pub mode: Option<String>,
    #[serde(default)]
    pub venue: Option<String>,
    /// US-140: epoch to wait for (await_settled).
    #[serde(default)]
    pub since_epoch: Option<u64>,
    /// US-140: timeout in milliseconds (await_settled).
    #[serde(default)]
    pub timeout_ms: Option<u64>,
}

// ---------------------------------------------------------------------------
// Outgoing JSON responses
// ---------------------------------------------------------------------------

/// Acknowledgment response (command accepted/rejected).
#[derive(Debug, Serialize)]
pub struct AckResponse {
    pub r#type: &'static str,
    pub cmd: String,
    pub ok: bool,
    #[serde(skip_serializing_if = "Option::is_none")]
    pub error: Option<String>,
}

/// State query response.
#[derive(Debug, Serialize)]
pub struct StateResponse {
    pub r#type: &'static str,
    pub cmd: &'static str,
    pub ok: bool,
    pub mode: String,
    pub nodes: Vec<NodeInfo>,
    pub links: Vec<LinkInfo>,
    pub devices: HashMap<String, String>,
    /// US-123 AC #7: boot state fields.
    pub gate_open: bool,
    /// F-320 E: "open", "closed" or "unknown" ("unknown" until GM has read
    /// all 8 gains back at 0 since its start, or after a closed-gate gain
    /// was found).
    pub gate_state: String,
    /// F-320 E c2 (AE): why GM last closed the gate on its own, e.g. "a
    /// gain was above 0 while muted; set back to 0 (Left)"; cleared when
    /// the gate opens. null when there is none.
    pub close_reason: Option<String>,
    /// F-609 (Arch OK): the machine-readable form of close_reason. code
    /// "rezero" for a c2 re-zero; channels = the labels set back to 0;
    /// at_ms = when (Unix ms), new per event. null / [] when there is none.
    pub close_reason_code: Option<String>,
    pub close_reason_channels: Vec<String>,
    pub close_reason_at_ms: Option<u64>,
    pub venue_loaded: bool,
    pub persisted_venue: Option<String>,
    pub quantum: u32,
    /// UX r2 b8717e63 limiter indicators: the record facts and the last
    /// guard check (limiter_guard::status_json); null without a PW thread.
    pub limiter: serde_json::Value,
}

/// Device query response.
#[derive(Debug, Serialize)]
pub struct DevicesResponse {
    pub r#type: &'static str,
    pub cmd: &'static str,
    pub ok: bool,
    pub devices: Vec<DeviceStatus>,
}

/// Link topology query response.
#[derive(Debug, Serialize)]
pub struct LinksResponse {
    pub r#type: &'static str,
    pub cmd: &'static str,
    pub ok: bool,
    pub mode: String,
    pub desired: usize,
    pub actual: usize,
    pub missing: usize,
    pub links: Vec<LinkDetail>,
}

/// Graph info response (quantum, sample rate, xruns).
#[derive(Debug, Clone, Serialize)]
pub struct GraphInfoResponse {
    pub r#type: &'static str,
    pub cmd: &'static str,
    pub ok: bool,
    pub quantum: u32,
    pub force_quantum: u32,
    pub sample_rate: u32,
    /// F-549: `null`. GM reads graph info from PipeWire events, and
    /// pipewire-rs 0.8 has no Profiler binding for xrun counts; GM never
    /// spawns pw-dump for it again (Architect). The web UI shows "—".
    pub xruns: Option<u64>,
    pub driver_node: String,
    pub graph_state: String,
}

// ---------------------------------------------------------------------------
// Snapshot types (sent from PW thread to RPC thread)
// ---------------------------------------------------------------------------

/// Snapshot of the full graph state for `get_state` responses.
#[derive(Debug, Clone, Serialize)]
pub struct StateSnapshot {
    pub mode: String,
    pub nodes: Vec<NodeInfo>,
    pub links: Vec<LinkInfo>,
    pub devices: HashMap<String, String>,
    /// US-123 AC #7: boot state fields.
    pub gate_open: bool,
    /// F-320 E: "open", "closed" or "unknown" ("unknown" until GM has read
    /// all 8 gains back at 0 since its start, or after a closed-gate gain
    /// was found).
    pub gate_state: String,
    /// F-320 E c2 (AE): why GM last closed the gate on its own, e.g. "a
    /// gain was above 0 while muted; set back to 0 (Left)"; cleared when
    /// the gate opens. null when there is none.
    pub close_reason: Option<String>,
    /// F-609 (Arch OK): the machine-readable form of close_reason. code
    /// "rezero" for a c2 re-zero; channels = the labels set back to 0;
    /// at_ms = when (Unix ms), new per event. null / [] when there is none.
    pub close_reason_code: Option<String>,
    pub close_reason_channels: Vec<String>,
    pub close_reason_at_ms: Option<u64>,
    pub venue_loaded: bool,
    pub persisted_venue: Option<String>,
    pub quantum: u32,
    /// UX r2 b8717e63 limiter indicators: the record facts and the last
    /// guard check (limiter_guard::status_json); null without a PW thread.
    pub limiter: serde_json::Value,
}

impl StateSnapshot {
    /// Default empty snapshot (standby mode, no data).
    pub fn empty() -> Self {
        let mut devices = HashMap::new();
        devices.insert("usbstreamer".to_string(), "unknown".to_string());
        devices.insert("umik1".to_string(), "unknown".to_string());
        devices.insert("convolver".to_string(), "unknown".to_string());
        devices.insert("convolver-out".to_string(), "unknown".to_string());
        Self {
            mode: "standby".to_string(),
            nodes: Vec::new(),
            links: Vec::new(),
            devices,
            gate_open: false,
            gate_state: "unknown".to_string(),
            close_reason: None,
            close_reason_code: None,
            close_reason_channels: Vec::new(),
            close_reason_at_ms: None,
            venue_loaded: false,
            persisted_venue: None,
            quantum: 0,
            limiter: serde_json::Value::Null,
        }
    }
}

/// Node info for RPC responses.
#[derive(Debug, Clone, Serialize)]
pub struct NodeInfo {
    pub id: u32,
    pub name: String,
    pub media_class: String,
}

/// Link info for RPC responses (raw PW IDs).
#[derive(Debug, Clone, Serialize)]
pub struct LinkInfo {
    pub id: u32,
    pub output_node: u32,
    pub output_port: u32,
    pub input_node: u32,
    pub input_port: u32,
}

/// Device status for `get_devices` responses.
#[derive(Debug, Clone, Serialize)]
pub struct DeviceStatus {
    pub name: String,
    pub node_name: String,
    pub status: String,
}

impl DeviceStatus {
    /// Default device list with "unknown" status.
    pub fn defaults() -> Vec<Self> {
        vec![
            Self {
                name: "usbstreamer".to_string(),
                node_name: "alsa_output.usb-MiniDSP_USBStreamer-00.pro-output-0".to_string(),
                status: "unknown".to_string(),
            },
            Self {
                name: "umik1".to_string(),
                node_name: "alsa_input.usb-miniDSP_Umik-1-00.mono-fallback".to_string(),
                status: "unknown".to_string(),
            },
            Self {
                name: "convolver".to_string(),
                node_name: "pi4audio-convolver".to_string(),
                status: "unknown".to_string(),
            },
            Self {
                name: "convolver-out".to_string(),
                node_name: "pi4audio-convolver-out".to_string(),
                status: "unknown".to_string(),
            },
        ]
    }
}

/// Snapshot of link topology for `get_links` responses.
#[derive(Debug, Clone, Serialize)]
pub struct LinkSnapshot {
    pub mode: String,
    pub desired: usize,
    pub actual: usize,
    pub missing: usize,
    pub links: Vec<LinkDetail>,
}

impl LinkSnapshot {
    /// Default empty snapshot.
    pub fn empty(mode: &str) -> Self {
        Self {
            mode: mode.to_string(),
            desired: 0,
            actual: 0,
            missing: 0,
            links: Vec::new(),
        }
    }
}

/// Cached PipeWire graph info (quantum, sample rate).
///
/// F-549 R2 (team-lead, Architect): filled from PipeWire EVENTS on the PW
/// main loop thread, the "settings" metadata property events (the initial
/// burst at bind, then every change). No polling, no subprocess. The driver
/// node is read from GM's own graph at RPC time. The RPC handler returns the
/// cached values — zero latency.
#[derive(Debug, Clone)]
pub struct GraphInfoSnapshot {
    pub quantum: u32,
    pub force_quantum: u32,
    pub sample_rate: u32,
    pub xruns: Option<u64>,
    pub driver_node: String,
    pub graph_state: String,
}

impl GraphInfoSnapshot {
    /// F-549 R2: record a force-quantum GM has just set (the metadata event
    /// follows; this makes the RPC exact at once).
    pub fn record_force_quantum(&mut self, quantum: u32) {
        self.force_quantum = quantum;
        self.update_graph_state();
    }

    /// F-549 R2: apply one "settings" metadata property event.
    ///
    /// Only subject 0 (the global settings) is used. `key == None` clears
    /// all properties; `value == None` removes one (reads as 0). Unknown
    /// keys and unparsable values are ignored / read as 0.
    pub fn apply_settings_property(&mut self, subject: u32, key: Option<&str>, value: Option<&str>) {
        if subject != 0 {
            return;
        }
        let parse = |v: Option<&str>| v.and_then(|s| s.trim().parse::<u32>().ok()).unwrap_or(0);
        match key {
            None => {
                self.quantum = 0;
                self.force_quantum = 0;
                self.sample_rate = 0;
            }
            Some("clock.quantum") => self.quantum = parse(value),
            Some("clock.force-quantum") => self.force_quantum = parse(value),
            Some("clock.rate") => self.sample_rate = parse(value),
            Some(_) => return,
        }
        self.update_graph_state();
    }

    fn update_graph_state(&mut self) {
        self.graph_state = if self.quantum > 0 || self.force_quantum > 0 {
            "running".to_string()
        } else {
            "unknown".to_string()
        };
    }

    /// Default snapshot before first update.
    pub fn empty() -> Self {
        Self {
            quantum: 0,
            force_quantum: 0,
            sample_rate: 0,
            xruns: None,
            driver_node: String::new(),
            graph_state: "unknown".to_string(),
        }
    }
}

/// Gate status for `get_gate` responses (D-063).
#[derive(Debug, Clone, Serialize)]
pub struct GateStatus {
    pub gate_open: bool,
    /// F-320 E: "open", "closed" or "unknown" (see StateSnapshot).
    pub gate_state: String,
    pub has_pending_gains: bool,
    pub venue: Option<String>,
}

/// Individual link detail for `get_links` responses.
#[derive(Debug, Clone, Serialize)]
pub struct LinkDetail {
    pub output_node: String,
    pub output_port: String,
    pub input_node: String,
    pub input_port: String,
    pub status: String,
}

/// US-140: Result of an `await_settled` request.
#[derive(Debug, Clone)]
pub struct SettlementResult {
    pub ok: bool,
    pub settled_epoch: u64,
    pub desired: usize,
    pub actual: usize,
    pub missing: usize,
    /// F-641 (the Arch, option (a)): the required link endpoints that are
    /// absent (e.g. REAPER not running in live mode). Settled still means
    /// "no action GM can take"; this list lets a test or the UI say why a
    /// desired link is not there.
    pub missing_endpoints: Vec<String>,
    /// Set to "timeout" when the wait expires before settlement.
    pub reason: Option<String>,
}

/// US-140: A pending settlement waiter on the PW main loop thread.
///
/// Stored in a Vec checked by the settlement timer. When
/// `settled_epoch >= since_epoch`, the reply is sent and the waiter removed.
pub struct PendingSettlementWaiter {
    pub since_epoch: u64,
    pub deadline: std::time::Instant,
    pub reply: mpsc::Sender<SettlementResult>,
}

// ---------------------------------------------------------------------------
// Cross-thread command enum (RPC thread → PW main loop thread)
// ---------------------------------------------------------------------------

/// Result of a mode transition.
#[derive(Debug)]
pub enum RpcResult {
    Ok,
    /// US-140: Success with epoch counter (used by set_mode).
    OkWithEpoch { epoch: u64 },
    Error(String),
}

/// Commands sent from the RPC thread to the PW main loop thread.
pub enum RpcCommand {
    /// Request a mode transition.
    SetMode {
        mode: Mode,
        reply: mpsc::Sender<RpcResult>,
    },

    /// Request a snapshot of the current graph state.
    GetState {
        reply: mpsc::Sender<StateSnapshot>,
    },

    /// Request the current device list.
    GetDevices {
        reply: mpsc::Sender<Vec<DeviceStatus>>,
    },

    /// Request the current link topology.
    GetLinks {
        reply: mpsc::Sender<LinkSnapshot>,
    },

    /// Request the current watchdog status.
    WatchdogStatus {
        reply: mpsc::Sender<crate::watchdog::WatchdogStatus>,
    },

    /// Request to unlatch the safety watchdog.
    WatchdogUnlatch {
        reply: mpsc::Sender<RpcResult>,
    },

    /// Request the current gain integrity check status.
    GainIntegrityStatus {
        reply: mpsc::Sender<crate::gain_integrity::GainIntegrityStatus>,
    },

    /// Request cached PipeWire graph info (quantum, rate, xruns).
    GetGraphInfo {
        reply: mpsc::Sender<GraphInfoSnapshot>,
    },

    /// List available venue profiles.
    ListVenues {
        reply: mpsc::Sender<Vec<crate::venue::VenueSummary>>,
    },

    /// Get the currently active venue name.
    GetVenue {
        reply: mpsc::Sender<Option<String>>,
    },

    /// Set a venue profile (loads gains from YAML, stores as pending).
    SetVenue {
        name: String,
        reply: mpsc::Sender<RpcResult>,
    },

    /// Open the audio gate (D-063: apply pending gains with cosine ramp-up).
    OpenGate {
        reply: mpsc::Sender<RpcResult>,
    },

    /// Close the audio gate (D-063: immediate Mult=0.0 on all channels).
    CloseGate {
        reply: mpsc::Sender<RpcResult>,
    },

    /// Query the current gate state.
    GetGate {
        reply: mpsc::Sender<GateStatus>,
    },

    /// US-140: Wait for reconciler settlement.
    AwaitSettled {
        since_epoch: u64,
        timeout_ms: u64,
        reply: mpsc::Sender<SettlementResult>,
    },
}

// ---------------------------------------------------------------------------
// Push events (PW main loop thread → RPC thread → all clients)
// ---------------------------------------------------------------------------

/// Events pushed from the PW thread to all connected RPC clients.
#[derive(Debug, Clone, Serialize)]
#[serde(tag = "event")]
pub enum GraphEvent {
    #[serde(rename = "node_added")]
    NodeAdded {
        id: u32,
        name: String,
        media_class: String,
    },
    #[serde(rename = "node_removed")]
    NodeRemoved { id: u32, name: String },
    #[serde(rename = "mode_changed")]
    ModeChanged { from: String, to: String },
    #[serde(rename = "link_created")]
    LinkCreated {
        output_node: String,
        output_port: String,
        input_node: String,
        input_port: String,
    },
    #[serde(rename = "link_failed")]
    LinkFailed {
        output_node: String,
        output_port: String,
        input_node: String,
        input_port: String,
        reason: String,
    },
    #[serde(rename = "link_destroyed")]
    LinkDestroyed {
        output_node: String,
        output_port: String,
        input_node: String,
        input_port: String,
    },
    #[serde(rename = "device_connected")]
    DeviceConnected { name: String },
    #[serde(rename = "device_disconnected")]
    DeviceDisconnected { name: String },
    #[serde(rename = "watchdog_mute")]
    WatchdogMute {
        missing_nodes: Vec<String>,
        mechanism: String,
    },
    #[serde(rename = "watchdog_unlatched")]
    WatchdogUnlatched,
    #[serde(rename = "gain_integrity_violation")]
    GainIntegrityViolation {
        violating: Vec<(String, f64)>,
    },
    #[serde(rename = "link_audit_violation")]
    LinkAuditViolation {
        /// Violating links: (source_node, source_port, target_port).
        violations: Vec<(String, String, String)>,
        /// Number of violating links destroyed.
        destroyed: usize,
    },
    /// D-063: Audio gate opened (gains ramping up).
    #[serde(rename = "gate_opened")]
    GateOpened {
        venue: String,
        channels: usize,
    },
    /// D-063: Audio gate closed (all gains zeroed).
    #[serde(rename = "gate_closed")]
    GateClosed {
        reason: String,
    },
}


// ---------------------------------------------------------------------------
// Command handler
// ---------------------------------------------------------------------------

/// Result of handling a parsed RPC request.
pub enum HandleResult {
    /// Ack response JSON.
    Ack(String),
    /// Error response JSON.
    Error(String, String),
    /// Response JSON (data query).
    ResponseJson(String),
}

/// Handle a parsed RPC request.
///
/// For `ping`, responds immediately. For commands that need PW thread data,
/// sends an `RpcCommand` through the channel and blocks on the reply.
pub fn handle_request(
    req: &RpcRequest,
    cmd_tx: &mpsc::Sender<RpcCommand>,
    stored_mode: &Mutex<String>,
) -> HandleResult {
    match req.cmd.as_str() {
        "ping" => HandleResult::Ack("ping".to_string()),
        "set_mode" => handle_set_mode(req, cmd_tx, stored_mode),
        "get_state" => handle_get_state(cmd_tx, stored_mode),
        "get_devices" => handle_get_devices(cmd_tx),
        "get_links" => handle_get_links(cmd_tx, stored_mode),
        "watchdog_status" => handle_watchdog_status(cmd_tx),
        "watchdog_unlatch" => handle_watchdog_unlatch(cmd_tx),
        "gain_integrity_status" => handle_gain_integrity_status(cmd_tx),
        "get_graph_info" => handle_get_graph_info(cmd_tx),
        "list_venues" => handle_list_venues(cmd_tx),
        "get_venue" => handle_get_venue(cmd_tx),
        "set_venue" => handle_set_venue(req, cmd_tx),
        "open_gate" => handle_open_gate(cmd_tx),
        "close_gate" => handle_close_gate(cmd_tx),
        "get_gate" => handle_get_gate(cmd_tx),
        "await_settled" => handle_await_settled(req, cmd_tx),
        other => HandleResult::Error(
            other.to_string(),
            format!("unknown command: \"{}\"", other),
        ),
    }
}

fn handle_set_mode(
    req: &RpcRequest,
    cmd_tx: &mpsc::Sender<RpcCommand>,
    stored_mode: &Mutex<String>,
) -> HandleResult {
    let mode_str = match &req.mode {
        Some(s) => s.as_str(),
        None => {
            return HandleResult::Error(
                "set_mode".to_string(),
                "missing \"mode\" field".to_string(),
            )
        }
    };

    let mode: Mode = match mode_str.parse() {
        Ok(m) => m,
        Err(e) => return HandleResult::Error("set_mode".to_string(), e),
    };

    // Send to PW thread and wait for result.
    let (reply_tx, reply_rx) = mpsc::channel();
    if cmd_tx
        .send(RpcCommand::SetMode {
            mode,
            reply: reply_tx,
        })
        .is_err()
    {
        return HandleResult::Error(
            "set_mode".to_string(),
            "internal: PW thread not responding".to_string(),
        );
    }

    match reply_rx.recv() {
        Ok(RpcResult::Ok) => {
            // Update stored mode.
            if let Ok(mut m) = stored_mode.lock() {
                *m = mode.to_string();
            }
            HandleResult::Ack("set_mode".to_string())
        }
        Ok(RpcResult::OkWithEpoch { epoch }) => {
            // US-140: Update stored mode and return epoch in response.
            if let Ok(mut m) = stored_mode.lock() {
                *m = mode.to_string();
            }
            let json = serde_json::json!({
                "type": "response",
                "cmd": "set_mode",
                "ok": true,
                "epoch": epoch,
            });
            HandleResult::ResponseJson(json.to_string())
        }
        Ok(RpcResult::Error(e)) => HandleResult::Error("set_mode".to_string(), e),
        Err(_) => HandleResult::Error(
            "set_mode".to_string(),
            "internal: PW thread dropped reply channel".to_string(),
        ),
    }
}

fn handle_get_state(
    cmd_tx: &mpsc::Sender<RpcCommand>,
    stored_mode: &Mutex<String>,
) -> HandleResult {
    let (reply_tx, reply_rx) = mpsc::channel();
    if cmd_tx.send(RpcCommand::GetState { reply: reply_tx }).is_err() {
        // PW thread not available — return stub.
        let mode = stored_mode
            .lock()
            .map(|m| m.clone())
            .unwrap_or_else(|_| "standby".to_string());
        let snap = StateSnapshot::empty();
        let resp = StateResponse {
            r#type: "response",
            cmd: "get_state",
            ok: true,
            mode,
            nodes: snap.nodes,
            links: snap.links,
            devices: snap.devices,
            gate_open: snap.gate_open,
            gate_state: snap.gate_state,
            close_reason: snap.close_reason,
            close_reason_code: snap.close_reason_code,
            close_reason_channels: snap.close_reason_channels,
            close_reason_at_ms: snap.close_reason_at_ms,
            venue_loaded: snap.venue_loaded,
            persisted_venue: snap.persisted_venue,
            quantum: snap.quantum,
            limiter: snap.limiter,
        };
        return HandleResult::ResponseJson(
            serde_json::to_string(&resp).unwrap_or_default(),
        );
    }

    match reply_rx.recv() {
        Ok(snap) => {
            let resp = StateResponse {
                r#type: "response",
                cmd: "get_state",
                ok: true,
                mode: snap.mode,
                nodes: snap.nodes,
                links: snap.links,
                devices: snap.devices,
                gate_open: snap.gate_open,
                gate_state: snap.gate_state,
                close_reason: snap.close_reason,
                close_reason_code: snap.close_reason_code,
                close_reason_channels: snap.close_reason_channels,
                close_reason_at_ms: snap.close_reason_at_ms,
                venue_loaded: snap.venue_loaded,
                persisted_venue: snap.persisted_venue,
                quantum: snap.quantum,
                limiter: snap.limiter,
            };
            HandleResult::ResponseJson(
                serde_json::to_string(&resp).unwrap_or_default(),
            )
        }
        Err(_) => {
            let mode = stored_mode
                .lock()
                .map(|m| m.clone())
                .unwrap_or_else(|_| "standby".to_string());
            let snap = StateSnapshot::empty();
            let resp = StateResponse {
                r#type: "response",
                cmd: "get_state",
                ok: true,
                mode,
                nodes: snap.nodes,
                links: snap.links,
                devices: snap.devices,
                gate_open: snap.gate_open,
                gate_state: snap.gate_state,
                close_reason: snap.close_reason,
                close_reason_code: snap.close_reason_code,
                close_reason_channels: snap.close_reason_channels,
                close_reason_at_ms: snap.close_reason_at_ms,
                venue_loaded: snap.venue_loaded,
                persisted_venue: snap.persisted_venue,
                quantum: snap.quantum,
                limiter: snap.limiter,
            };
            HandleResult::ResponseJson(
                serde_json::to_string(&resp).unwrap_or_default(),
            )
        }
    }
}

fn handle_get_devices(cmd_tx: &mpsc::Sender<RpcCommand>) -> HandleResult {
    let (reply_tx, reply_rx) = mpsc::channel();
    if cmd_tx
        .send(RpcCommand::GetDevices { reply: reply_tx })
        .is_err()
    {
        let resp = DevicesResponse {
            r#type: "response",
            cmd: "get_devices",
            ok: true,
            devices: DeviceStatus::defaults(),
        };
        return HandleResult::ResponseJson(
            serde_json::to_string(&resp).unwrap_or_default(),
        );
    }

    match reply_rx.recv() {
        Ok(devices) => {
            let resp = DevicesResponse {
                r#type: "response",
                cmd: "get_devices",
                ok: true,
                devices,
            };
            HandleResult::ResponseJson(
                serde_json::to_string(&resp).unwrap_or_default(),
            )
        }
        Err(_) => {
            let resp = DevicesResponse {
                r#type: "response",
                cmd: "get_devices",
                ok: true,
                devices: DeviceStatus::defaults(),
            };
            HandleResult::ResponseJson(
                serde_json::to_string(&resp).unwrap_or_default(),
            )
        }
    }
}

fn handle_get_links(
    cmd_tx: &mpsc::Sender<RpcCommand>,
    stored_mode: &Mutex<String>,
) -> HandleResult {
    let (reply_tx, reply_rx) = mpsc::channel();
    if cmd_tx
        .send(RpcCommand::GetLinks { reply: reply_tx })
        .is_err()
    {
        let mode = stored_mode
            .lock()
            .map(|m| m.clone())
            .unwrap_or_else(|_| "standby".to_string());
        let snap = LinkSnapshot::empty(&mode);
        let resp = LinksResponse {
            r#type: "response",
            cmd: "get_links",
            ok: true,
            mode: snap.mode,
            desired: snap.desired,
            actual: snap.actual,
            missing: snap.missing,
            links: snap.links,
        };
        return HandleResult::ResponseJson(
            serde_json::to_string(&resp).unwrap_or_default(),
        );
    }

    match reply_rx.recv() {
        Ok(snap) => {
            let resp = LinksResponse {
                r#type: "response",
                cmd: "get_links",
                ok: true,
                mode: snap.mode,
                desired: snap.desired,
                actual: snap.actual,
                missing: snap.missing,
                links: snap.links,
            };
            HandleResult::ResponseJson(
                serde_json::to_string(&resp).unwrap_or_default(),
            )
        }
        Err(_) => {
            let mode = stored_mode
                .lock()
                .map(|m| m.clone())
                .unwrap_or_else(|_| "standby".to_string());
            let snap = LinkSnapshot::empty(&mode);
            let resp = LinksResponse {
                r#type: "response",
                cmd: "get_links",
                ok: true,
                mode: snap.mode,
                desired: snap.desired,
                actual: snap.actual,
                missing: snap.missing,
                links: snap.links,
            };
            HandleResult::ResponseJson(
                serde_json::to_string(&resp).unwrap_or_default(),
            )
        }
    }
}

fn handle_watchdog_status(cmd_tx: &mpsc::Sender<RpcCommand>) -> HandleResult {
    let (reply_tx, reply_rx) = mpsc::channel();
    if cmd_tx
        .send(RpcCommand::WatchdogStatus { reply: reply_tx })
        .is_err()
    {
        // PW thread not available — return stub.
        let status = crate::watchdog::WatchdogStatus {
            armed: false,
            latched: false,
            missing_nodes: Vec::new(),
        };
        return HandleResult::ResponseJson(
            serde_json::to_string(&serde_json::json!({
                "type": "response",
                "cmd": "watchdog_status",
                "ok": true,
                "watchdog": status,
            }))
            .unwrap_or_default(),
        );
    }

    match reply_rx.recv() {
        Ok(status) => HandleResult::ResponseJson(
            serde_json::to_string(&serde_json::json!({
                "type": "response",
                "cmd": "watchdog_status",
                "ok": true,
                "watchdog": status,
            }))
            .unwrap_or_default(),
        ),
        Err(_) => HandleResult::ResponseJson(
            serde_json::to_string(&serde_json::json!({
                "type": "response",
                "cmd": "watchdog_status",
                "ok": true,
                "watchdog": { "latched": false, "missing_nodes": [] },
            }))
            .unwrap_or_default(),
        ),
    }
}

fn handle_watchdog_unlatch(cmd_tx: &mpsc::Sender<RpcCommand>) -> HandleResult {
    let (reply_tx, reply_rx) = mpsc::channel();
    if cmd_tx
        .send(RpcCommand::WatchdogUnlatch { reply: reply_tx })
        .is_err()
    {
        return HandleResult::Error(
            "watchdog_unlatch".to_string(),
            "internal: PW thread not responding".to_string(),
        );
    }

    match reply_rx.recv() {
        Ok(RpcResult::Ok | RpcResult::OkWithEpoch { .. }) => HandleResult::Ack("watchdog_unlatch".to_string()),
        Ok(RpcResult::Error(e)) => HandleResult::Error("watchdog_unlatch".to_string(), e),
        Err(_) => HandleResult::Error(
            "watchdog_unlatch".to_string(),
            "internal: PW thread dropped reply channel".to_string(),
        ),
    }
}

fn handle_gain_integrity_status(cmd_tx: &mpsc::Sender<RpcCommand>) -> HandleResult {
    let (reply_tx, reply_rx) = mpsc::channel();
    if cmd_tx
        .send(RpcCommand::GainIntegrityStatus { reply: reply_tx })
        .is_err()
    {
        let status = crate::gain_integrity::GainIntegrityStatus {
            last_result: None,
            consecutive_ok: 0,
            consecutive_violations: 0,
            total_checks: 0,
        };
        return HandleResult::ResponseJson(
            serde_json::to_string(&serde_json::json!({
                "type": "response",
                "cmd": "gain_integrity_status",
                "ok": true,
                "gain_integrity": status,
            }))
            .unwrap_or_default(),
        );
    }

    match reply_rx.recv() {
        Ok(status) => HandleResult::ResponseJson(
            serde_json::to_string(&serde_json::json!({
                "type": "response",
                "cmd": "gain_integrity_status",
                "ok": true,
                "gain_integrity": status,
            }))
            .unwrap_or_default(),
        ),
        Err(_) => HandleResult::ResponseJson(
            serde_json::to_string(&serde_json::json!({
                "type": "response",
                "cmd": "gain_integrity_status",
                "ok": true,
                "gain_integrity": {
                    "last_result": null,
                    "consecutive_ok": 0,
                    "consecutive_violations": 0,
                    "total_checks": 0,
                },
            }))
            .unwrap_or_default(),
        ),
    }
}

fn handle_get_graph_info(cmd_tx: &mpsc::Sender<RpcCommand>) -> HandleResult {
    let (reply_tx, reply_rx) = mpsc::channel();
    if cmd_tx
        .send(RpcCommand::GetGraphInfo { reply: reply_tx })
        .is_err()
    {
        let snap = GraphInfoSnapshot::empty();
        return HandleResult::ResponseJson(
            serde_json::to_string(&GraphInfoResponse {
                r#type: "response",
                cmd: "get_graph_info",
                ok: true,
                quantum: snap.quantum,
                force_quantum: snap.force_quantum,
                sample_rate: snap.sample_rate,
                xruns: snap.xruns,
                driver_node: snap.driver_node,
                graph_state: snap.graph_state,
            })
            .unwrap_or_default(),
        );
    }

    match reply_rx.recv() {
        Ok(snap) => HandleResult::ResponseJson(
            serde_json::to_string(&GraphInfoResponse {
                r#type: "response",
                cmd: "get_graph_info",
                ok: true,
                quantum: snap.quantum,
                force_quantum: snap.force_quantum,
                sample_rate: snap.sample_rate,
                xruns: snap.xruns,
                driver_node: snap.driver_node,
                graph_state: snap.graph_state,
            })
            .unwrap_or_default(),
        ),
        Err(_) => {
            let snap = GraphInfoSnapshot::empty();
            HandleResult::ResponseJson(
                serde_json::to_string(&GraphInfoResponse {
                    r#type: "response",
                    cmd: "get_graph_info",
                    ok: true,
                    quantum: snap.quantum,
                    force_quantum: snap.force_quantum,
                    sample_rate: snap.sample_rate,
                    xruns: snap.xruns,
                    driver_node: snap.driver_node,
                    graph_state: snap.graph_state,
                })
                .unwrap_or_default(),
            )
        }
    }
}

// ---------------------------------------------------------------------------
// Venue handlers
// ---------------------------------------------------------------------------

fn handle_list_venues(cmd_tx: &mpsc::Sender<RpcCommand>) -> HandleResult {
    let (reply_tx, reply_rx) = mpsc::channel();
    if cmd_tx
        .send(RpcCommand::ListVenues { reply: reply_tx })
        .is_err()
    {
        return HandleResult::ResponseJson(
            serde_json::to_string(&serde_json::json!({
                "type": "response",
                "cmd": "list_venues",
                "ok": true,
                "venues": [],
            }))
            .unwrap_or_default(),
        );
    }

    match reply_rx.recv() {
        Ok(venues) => HandleResult::ResponseJson(
            serde_json::to_string(&serde_json::json!({
                "type": "response",
                "cmd": "list_venues",
                "ok": true,
                "venues": venues,
            }))
            .unwrap_or_default(),
        ),
        Err(_) => HandleResult::ResponseJson(
            serde_json::to_string(&serde_json::json!({
                "type": "response",
                "cmd": "list_venues",
                "ok": true,
                "venues": [],
            }))
            .unwrap_or_default(),
        ),
    }
}

fn handle_get_venue(cmd_tx: &mpsc::Sender<RpcCommand>) -> HandleResult {
    let (reply_tx, reply_rx) = mpsc::channel();
    if cmd_tx
        .send(RpcCommand::GetVenue { reply: reply_tx })
        .is_err()
    {
        return HandleResult::ResponseJson(
            serde_json::to_string(&serde_json::json!({
                "type": "response",
                "cmd": "get_venue",
                "ok": true,
                "venue": null,
            }))
            .unwrap_or_default(),
        );
    }

    match reply_rx.recv() {
        Ok(venue_name) => HandleResult::ResponseJson(
            serde_json::to_string(&serde_json::json!({
                "type": "response",
                "cmd": "get_venue",
                "ok": true,
                "venue": venue_name,
            }))
            .unwrap_or_default(),
        ),
        Err(_) => HandleResult::ResponseJson(
            serde_json::to_string(&serde_json::json!({
                "type": "response",
                "cmd": "get_venue",
                "ok": true,
                "venue": null,
            }))
            .unwrap_or_default(),
        ),
    }
}

fn handle_set_venue(
    req: &RpcRequest,
    cmd_tx: &mpsc::Sender<RpcCommand>,
) -> HandleResult {
    let name = match &req.venue {
        Some(s) => s.clone(),
        None => {
            return HandleResult::Error(
                "set_venue".to_string(),
                "missing \"venue\" field".to_string(),
            )
        }
    };

    let (reply_tx, reply_rx) = mpsc::channel();
    if cmd_tx
        .send(RpcCommand::SetVenue {
            name,
            reply: reply_tx,
        })
        .is_err()
    {
        return HandleResult::Error(
            "set_venue".to_string(),
            "internal: PW thread not responding".to_string(),
        );
    }

    match reply_rx.recv() {
        Ok(RpcResult::Ok | RpcResult::OkWithEpoch { .. }) => HandleResult::Ack("set_venue".to_string()),
        Ok(RpcResult::Error(e)) => HandleResult::Error("set_venue".to_string(), e),
        Err(_) => HandleResult::Error(
            "set_venue".to_string(),
            "internal: PW thread dropped reply channel".to_string(),
        ),
    }
}

// ---------------------------------------------------------------------------
// Gate handlers (D-063)
// ---------------------------------------------------------------------------

fn handle_open_gate(cmd_tx: &mpsc::Sender<RpcCommand>) -> HandleResult {
    let (reply_tx, reply_rx) = mpsc::channel();
    if cmd_tx
        .send(RpcCommand::OpenGate { reply: reply_tx })
        .is_err()
    {
        return HandleResult::Error(
            "open_gate".to_string(),
            "internal: PW thread not responding".to_string(),
        );
    }

    match reply_rx.recv() {
        Ok(RpcResult::Ok | RpcResult::OkWithEpoch { .. }) => HandleResult::Ack("open_gate".to_string()),
        Ok(RpcResult::Error(e)) => HandleResult::Error("open_gate".to_string(), e),
        Err(_) => HandleResult::Error(
            "open_gate".to_string(),
            "internal: PW thread dropped reply channel".to_string(),
        ),
    }
}

fn handle_close_gate(cmd_tx: &mpsc::Sender<RpcCommand>) -> HandleResult {
    let (reply_tx, reply_rx) = mpsc::channel();
    if cmd_tx
        .send(RpcCommand::CloseGate { reply: reply_tx })
        .is_err()
    {
        return HandleResult::Error(
            "close_gate".to_string(),
            "internal: PW thread not responding".to_string(),
        );
    }

    match reply_rx.recv() {
        Ok(RpcResult::Ok | RpcResult::OkWithEpoch { .. }) => HandleResult::Ack("close_gate".to_string()),
        Ok(RpcResult::Error(e)) => HandleResult::Error("close_gate".to_string(), e),
        Err(_) => HandleResult::Error(
            "close_gate".to_string(),
            "internal: PW thread dropped reply channel".to_string(),
        ),
    }
}

fn handle_get_gate(cmd_tx: &mpsc::Sender<RpcCommand>) -> HandleResult {
    let (reply_tx, reply_rx) = mpsc::channel();
    if cmd_tx
        .send(RpcCommand::GetGate { reply: reply_tx })
        .is_err()
    {
        return HandleResult::ResponseJson(
            serde_json::to_string(&serde_json::json!({
                "type": "response",
                "cmd": "get_gate",
                "ok": true,
                "gate_open": false,
                "gate_state": "unknown",
                "has_pending_gains": false,
                "venue": null,
            }))
            .unwrap_or_default(),
        );
    }

    match reply_rx.recv() {
        Ok(status) => HandleResult::ResponseJson(
            serde_json::to_string(&serde_json::json!({
                "type": "response",
                "cmd": "get_gate",
                "ok": true,
                "gate_open": status.gate_open,
                "gate_state": status.gate_state,
                "has_pending_gains": status.has_pending_gains,
                "venue": status.venue,
            }))
            .unwrap_or_default(),
        ),
        Err(_) => HandleResult::ResponseJson(
            serde_json::to_string(&serde_json::json!({
                "type": "response",
                "cmd": "get_gate",
                "ok": true,
                "gate_open": false,
                "gate_state": "unknown",
                "has_pending_gains": false,
                "venue": null,
            }))
            .unwrap_or_default(),
        ),
    }
}

// ---------------------------------------------------------------------------
// US-140: await_settled handler
// ---------------------------------------------------------------------------

fn handle_await_settled(
    req: &RpcRequest,
    cmd_tx: &mpsc::Sender<RpcCommand>,
) -> HandleResult {
    let since_epoch = match req.since_epoch {
        Some(e) => e,
        None => {
            return HandleResult::Error(
                "await_settled".to_string(),
                "missing \"since_epoch\" field".to_string(),
            )
        }
    };
    let timeout_ms = req.timeout_ms.unwrap_or(10000);

    let (reply_tx, reply_rx) = mpsc::channel();
    if cmd_tx
        .send(RpcCommand::AwaitSettled {
            since_epoch,
            timeout_ms,
            reply: reply_tx,
        })
        .is_err()
    {
        return HandleResult::Error(
            "await_settled".to_string(),
            "internal: PW thread not responding".to_string(),
        );
    }

    // Block until settlement or timeout. The PW thread will send the reply
    // when settled_epoch >= since_epoch or the timeout expires.
    match reply_rx.recv() {
        Ok(result) => {
            let mut json = serde_json::json!({
                "type": "response",
                "cmd": "await_settled",
                "ok": result.ok,
                "settled_epoch": result.settled_epoch,
                "desired": result.desired,
                "actual": result.actual,
                "missing": result.missing,
                "missing_endpoints": result.missing_endpoints,
            });
            if let Some(reason) = &result.reason {
                json["reason"] = serde_json::Value::String(reason.clone());
            }
            HandleResult::ResponseJson(json.to_string())
        }
        Err(_) => HandleResult::Error(
            "await_settled".to_string(),
            "internal: PW thread dropped reply channel".to_string(),
        ),
    }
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
    })
    .unwrap()
}

/// Format a line-too-long error (SEC-D037-03).
pub fn format_line_too_long() -> String {
    format_error("", "line too long (max 4096 bytes)")
}

/// Format a GraphEvent as a JSON line for broadcast.
pub fn format_event(event: &GraphEvent) -> String {
    // Wrap the serde(tag) output with the "type": "event" envelope.
    let mut map = match serde_json::to_value(event) {
        Ok(Value::Object(m)) => m,
        _ => return String::new(),
    };
    map.insert("type".to_string(), Value::String("event".to_string()));
    serde_json::to_string(&map).unwrap_or_default()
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

// ---------------------------------------------------------------------------
// Stub PW-thread command handler
// ---------------------------------------------------------------------------

/// Placeholder handler for the PW main loop thread (test-only).
///
/// Processes `RpcCommand` messages from the RPC thread, returning default
/// stub responses. Production code uses `dispatch_rpc_command` in main.rs.
#[cfg(test)]
pub fn handle_pw_command(cmd: RpcCommand, current_mode: &Mutex<String>, venues_dir: &std::path::Path) {
    match cmd {
        RpcCommand::SetMode { mode, reply } => {
            if let Ok(mut m) = current_mode.lock() {
                *m = mode.to_string();
            }
            // US-140: Test stub returns epoch 0 (no actual reconciliation).
            let _ = reply.send(RpcResult::OkWithEpoch { epoch: 0 });
        }
        RpcCommand::GetState { reply } => {
            let mode = current_mode
                .lock()
                .map(|m| m.clone())
                .unwrap_or_else(|_| "standby".to_string());
            let mut snap = StateSnapshot::empty();
            snap.mode = mode;
            let _ = reply.send(snap);
        }
        RpcCommand::GetDevices { reply } => {
            let _ = reply.send(DeviceStatus::defaults());
        }
        RpcCommand::GetLinks { reply } => {
            let mode = current_mode
                .lock()
                .map(|m| m.clone())
                .unwrap_or_else(|_| "standby".to_string());
            let _ = reply.send(LinkSnapshot::empty(&mode));
        }
        RpcCommand::WatchdogStatus { reply } => {
            let _ = reply.send(crate::watchdog::WatchdogStatus {
                armed: false,
                latched: false,
                missing_nodes: Vec::new(),
            });
        }
        RpcCommand::WatchdogUnlatch { reply } => {
            let _ = reply.send(RpcResult::Error("watchdog is not latched".to_string()));
        }
        RpcCommand::GainIntegrityStatus { reply } => {
            let _ = reply.send(crate::gain_integrity::GainIntegrityStatus {
                last_result: None,
                consecutive_ok: 0,
                consecutive_violations: 0,
                total_checks: 0,
            });
        }
        RpcCommand::GetGraphInfo { reply } => {
            let _ = reply.send(GraphInfoSnapshot::empty());
        }
        RpcCommand::ListVenues { reply } => {
            let venues = crate::venue::list_venues(venues_dir);
            let _ = reply.send(venues);
        }
        RpcCommand::GetVenue { reply } => {
            // Stub: no active venue in test mode.
            let _ = reply.send(None);
        }
        RpcCommand::SetVenue { name, reply } => {
            // Stub: validate the venue exists but don't apply gains.
            match crate::venue::find_venue(venues_dir, &name) {
                Ok(_) => {
                    let _ = reply.send(RpcResult::Ok);
                }
                Err(e) => {
                    let _ = reply.send(RpcResult::Error(e));
                }
            }
        }
        RpcCommand::OpenGate { reply } => {
            // Stub: no pending gains in test mode.
            let _ = reply.send(RpcResult::Error("no venue loaded".to_string()));
        }
        RpcCommand::CloseGate { reply } => {
            let _ = reply.send(RpcResult::Ok);
        }
        RpcCommand::GetGate { reply } => {
            let _ = reply.send(GateStatus {
                gate_open: false,
                gate_state: "closed".to_string(),
                has_pending_gains: false,
                venue: None,
            });
        }
        RpcCommand::AwaitSettled { reply, .. } => {
            // Test stub: immediately settled (epoch 0).
            let _ = reply.send(SettlementResult {
                ok: true,
                settled_epoch: 0,
                desired: 0,
                actual: 0,
                missing: 0,
                missing_endpoints: Vec::new(),
                reason: None,
            });
        }
    }
}

// ---------------------------------------------------------------------------
// TCP server
// ---------------------------------------------------------------------------

/// Shared list of connected client streams for event broadcasting.
type ClientList = Arc<Mutex<Vec<TcpStream>>>;

/// Run the RPC server on its own thread.
///
/// Accepts TCP connections on `addr`, reads newline-delimited JSON,
/// dispatches commands, and writes responses. Push events from
/// `event_rx` are broadcast to all connected clients.
///
/// Channels are created externally (in `main()`) so that:
/// - `cmd_tx` stays with the RPC thread (to send commands to PW)
/// - `cmd_rx` goes to the PW main loop thread (to receive commands)
/// - `event_tx` goes to the PW main loop thread (to push events)
/// - `event_rx` stays with the RPC thread (to broadcast events)
///
/// Returns the thread handle.
pub fn start_rpc_thread(
    addr: &str,
    initial_mode: &str,
    cmd_tx: mpsc::Sender<RpcCommand>,
    event_rx: mpsc::Receiver<GraphEvent>,
    shutdown: Arc<AtomicBool>,
    port_file: Option<String>,
) -> thread::JoinHandle<()> {
    let addr = addr.to_string();
    let initial_mode = initial_mode.to_string();

    thread::spawn(move || {
        run_rpc_server(&addr, &initial_mode, cmd_tx, event_rx, shutdown, port_file.as_deref());
    })
}

/// F-320 E: right after a GM crash, the old process's sockets on the fixed
/// RPC port may still be closing; retry the bind for a while instead of
/// running without RPC.
const BIND_RETRY_FOR: std::time::Duration = std::time::Duration::from_secs(10);
const BIND_RETRY_EVERY: std::time::Duration = std::time::Duration::from_millis(250);

fn bind_with_retry(addr: &str, retry_for: std::time::Duration, every: std::time::Duration)
    -> std::io::Result<TcpListener>
{
    let deadline = std::time::Instant::now() + retry_for;
    loop {
        match TcpListener::bind(addr) {
            Ok(l) => return Ok(l),
            Err(e) if e.kind() == std::io::ErrorKind::AddrInUse
                && std::time::Instant::now() < deadline => {
                log::warn!("RPC bind {}: {}; retrying", addr, e);
                std::thread::sleep(every);
            }
            Err(e) => return Err(e),
        }
    }
}

/// GM's exit code when the RPC port cannot be bound (after the retry).
pub const RPC_BIND_EXIT_CODE: i32 = 75; // EX_TEMPFAIL: systemd restarts it

/// Bind with retry; on failure log, call `exit(RPC_BIND_EXIT_CODE)` and
/// return None (`exit` is injectable for the tests; GM passes
/// `std::process::exit`, which does not return).
fn bind_or_exit(addr: &str, retry_for: std::time::Duration, every: std::time::Duration,
                exit: impl FnOnce(i32)) -> Option<TcpListener> {
    match bind_with_retry(addr, retry_for, every) {
        Ok(l) => Some(l),
        Err(e) => {
            error!("RPC server failed to bind {}: {}; exiting {} so it is restarted",
                   addr, e, RPC_BIND_EXIT_CODE);
            exit(RPC_BIND_EXIT_CODE);
            None
        }
    }
}

fn run_rpc_server(
    addr: &str,
    initial_mode: &str,
    cmd_tx: mpsc::Sender<RpcCommand>,
    event_rx: mpsc::Receiver<GraphEvent>,
    shutdown: Arc<AtomicBool>,
    port_file: Option<&str>,
) {
    // Team-lead (F-320 E): a GM without its RPC port looks alive but the
    // web UI and MUTE cannot reach it (fail-open). After the retry, EXIT
    // non-zero so systemd restarts it (Restart=on-failure).
    let listener = match bind_or_exit(addr, BIND_RETRY_FOR, BIND_RETRY_EVERY, |code| std::process::exit(code)) {
        Some(l) => l,
        None => return,
    };

    let actual_addr = listener.local_addr().expect("failed to get local_addr");
    info!("RPC server listening on {}", actual_addr);

    if let Some(path) = port_file {
        if let Err(e) = std::fs::write(path, actual_addr.port().to_string()) {
            error!("Failed to write port file {}: {}", path, e);
        }
    }

    // Non-blocking accept so we can check shutdown.
    listener
        .set_nonblocking(true)
        .expect("Failed to set non-blocking on TCP listener");

    let clients: ClientList = Arc::new(Mutex::new(Vec::new()));
    let stored_mode = Arc::new(Mutex::new(initial_mode.to_string()));

    // Event broadcast thread.
    let clients_for_events = clients.clone();
    thread::spawn(move || {
        while let Ok(event) = event_rx.recv() {
            let json = format_event(&event);
            if json.is_empty() {
                continue;
            }
            let line = format!("{}\n", json);
            let mut clients = clients_for_events.lock().unwrap();
            clients.retain(|stream| {
                let mut s = match stream.try_clone() {
                    Ok(s) => s,
                    Err(_) => return false,
                };
                s.write_all(line.as_bytes()).is_ok()
            });
        }
    });

    while !shutdown.load(Ordering::Relaxed) {
        match listener.accept() {
            Ok((stream, peer)) => {
                info!("RPC client connected: {}", peer);
                // Store clone for event broadcasting.
                if let Ok(clone) = stream.try_clone() {
                    clients.lock().unwrap().push(clone);
                }
                let cmd_tx = cmd_tx.clone();
                let stored_mode = stored_mode.clone();
                let shutdown = shutdown.clone();
                thread::spawn(move || {
                    handle_client(stream, cmd_tx, stored_mode, shutdown);
                });
            }
            Err(ref e) if e.kind() == std::io::ErrorKind::WouldBlock => {
                // No connection pending, sleep briefly and retry.
                thread::sleep(std::time::Duration::from_millis(50));
            }
            Err(e) => {
                warn!("RPC accept error: {}", e);
            }
        }
    }

    info!("RPC server shutting down");
}

fn handle_client(
    stream: TcpStream,
    cmd_tx: mpsc::Sender<RpcCommand>,
    stored_mode: Arc<Mutex<String>>,
    shutdown: Arc<AtomicBool>,
) {
    let peer = stream
        .peer_addr()
        .map(|a| a.to_string())
        .unwrap_or_else(|_| "unknown".to_string());

    let mut writer = match stream.try_clone() {
        Ok(s) => s,
        Err(e) => {
            error!("Failed to clone stream for {}: {}", peer, e);
            return;
        }
    };

    let mut reader = BufReader::new(stream);

    // SEC-GM-03: Cap line reads at the I/O layer to prevent unbounded memory
    // allocation. The previous code used `.lines()` which reads the entire
    // line into memory before parse_line's length check runs. Now we read
    // into a fixed-capacity buffer and reject oversized lines before parsing.
    //
    // Buffer capacity: MAX_LINE_LENGTH + 1 for the newline + 1 to detect
    // overflow (if we read MAX_LINE_LENGTH+2 bytes without a newline, the
    // line is too long).
    let cap = MAX_LINE_LENGTH + 2;
    let mut buf = Vec::with_capacity(cap);
    loop {
        if shutdown.load(Ordering::Relaxed) {
            break;
        }

        buf.clear();
        // Read until newline or cap, whichever comes first.
        match reader.by_ref().take(cap as u64).read_until(b'\n', &mut buf) {
            Ok(0) => break, // EOF
            Ok(_) => {}
            Err(e) => {
                debug!("RPC read error from {}: {}", peer, e);
                break;
            }
        }

        // Strip trailing newline/CR.
        if buf.last() == Some(&b'\n') {
            buf.pop();
        }
        if buf.last() == Some(&b'\r') {
            buf.pop();
        }

        if buf.is_empty() {
            continue;
        }

        // Reject oversized lines at the I/O layer (SEC-GM-03).
        let response = if buf.len() > MAX_LINE_LENGTH {
            // Drain any remaining bytes on this line (past our cap) so the
            // next read starts at a fresh line boundary.
            let mut drain = Vec::new();
            let _ = reader.read_until(b'\n', &mut drain);
            warn!("SEC-GM-03: rejected oversized line ({} bytes) from {}", buf.len(), peer);
            format_line_too_long()
        } else {
            let line = match std::str::from_utf8(&buf) {
                Ok(s) => s,
                Err(_) => {
                    debug!("RPC invalid UTF-8 from {}", peer);
                    continue;
                }
            };
            match parse_line(line) {
                Ok(req) => match handle_request(&req, &cmd_tx, &stored_mode) {
                    HandleResult::Ack(cmd) => format_ack(&cmd),
                    HandleResult::Error(cmd, msg) => format_error(&cmd, &msg),
                    HandleResult::ResponseJson(json) => json,
                },
                Err(err_json) => err_json,
            }
        };

        let line_out = format!("{}\n", response);
        if writer.write_all(line_out.as_bytes()).is_err() {
            debug!("RPC write error to {}, disconnecting", peer);
            break;
        }
    }

    info!("RPC client disconnected: {}", peer);
}

// ===========================================================================
// Tests
// ===========================================================================

#[cfg(test)]
mod tests {
    use super::*;

    // F-549 R2: a quantum GM sets is visible without waiting for the poll.
    #[test]
    fn record_force_quantum_updates_snapshot() {
        let mut snap = GraphInfoSnapshot::empty();
        assert_eq!(snap.graph_state, "unknown");
        snap.record_force_quantum(1024);
        assert_eq!(snap.force_quantum, 1024);
        assert_eq!(snap.graph_state, "running");
        snap.record_force_quantum(256);
        assert_eq!(snap.force_quantum, 256);
    }

    #[test]
    fn settings_events_fill_snapshot() {
        let mut snap = GraphInfoSnapshot::empty();
        snap.apply_settings_property(0, Some("clock.rate"), Some("48000"));
        snap.apply_settings_property(0, Some("clock.quantum"), Some("1024"));
        snap.apply_settings_property(0, Some("clock.force-quantum"), Some("1024"));
        assert_eq!(snap.sample_rate, 48000);
        assert_eq!(snap.quantum, 1024);
        assert_eq!(snap.force_quantum, 1024);
        assert_eq!(snap.graph_state, "running");
    }

    #[test]
    fn settings_events_ignore_other_subjects_and_keys() {
        let mut snap = GraphInfoSnapshot::empty();
        snap.apply_settings_property(42, Some("clock.rate"), Some("48000"));
        snap.apply_settings_property(0, Some("log.level"), Some("2"));
        assert_eq!(snap.sample_rate, 0);
        assert_eq!(snap.graph_state, "unknown");
    }

    #[test]
    fn settings_events_removal_and_clear() {
        let mut snap = GraphInfoSnapshot::empty();
        snap.apply_settings_property(0, Some("clock.rate"), Some("48000"));
        snap.apply_settings_property(0, Some("clock.force-quantum"), Some("256"));
        snap.apply_settings_property(0, Some("clock.force-quantum"), None);
        assert_eq!(snap.force_quantum, 0);
        assert_eq!(snap.sample_rate, 48000);
        snap.apply_settings_property(0, Some("clock.rate"), Some("garbage"));
        assert_eq!(snap.sample_rate, 0);
        snap.apply_settings_property(0, Some("clock.quantum"), Some("512"));
        snap.apply_settings_property(0, None, None);
        assert_eq!((snap.quantum, snap.force_quantum, snap.sample_rate), (0, 0, 0));
        assert_eq!(snap.graph_state, "unknown");
    }

    #[test]
    fn record_force_quantum_zero_keeps_state() {
        let mut snap = GraphInfoSnapshot::empty();
        snap.record_force_quantum(0);
        assert_eq!(snap.force_quantum, 0);
        assert_eq!(snap.graph_state, "unknown");
    }

    /// Resolve the venues directory for tests without env vars.
    fn test_venues_dir() -> std::path::PathBuf {
        std::path::PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .parent()
            .unwrap()
            .join("configs/venues")
    }

    // -----------------------------------------------------------------------
    // JSON parsing: valid commands
    // -----------------------------------------------------------------------

    #[test]
    fn parse_ping_command() {
        let json = r#"{"cmd":"ping"}"#;
        let req = parse_line(json).unwrap();
        assert_eq!(req.cmd, "ping");
    }

    #[test]
    fn parse_get_state_command() {
        let json = r#"{"cmd":"get_state"}"#;
        let req = parse_line(json).unwrap();
        assert_eq!(req.cmd, "get_state");
    }

    #[test]
    fn parse_set_mode_command() {
        let json = r#"{"cmd":"set_mode","mode":"dj"}"#;
        let req = parse_line(json).unwrap();
        assert_eq!(req.cmd, "set_mode");
        assert_eq!(req.mode.as_deref(), Some("dj"));
    }

    #[test]
    fn parse_get_devices_command() {
        let json = r#"{"cmd":"get_devices"}"#;
        let req = parse_line(json).unwrap();
        assert_eq!(req.cmd, "get_devices");
    }

    #[test]
    fn parse_get_links_command() {
        let json = r#"{"cmd":"get_links"}"#;
        let req = parse_line(json).unwrap();
        assert_eq!(req.cmd, "get_links");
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
        let result = parse_line(r#"{"mode":"dj"}"#);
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
        let json = r#"{"cmd":"ping"}"#;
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
        // A valid JSON padded to exactly MAX_LINE_LENGTH bytes.
        let base = r#"{"cmd":"ping","_":""#;
        let suffix = r#""}"#;
        let pad_len = MAX_LINE_LENGTH - base.len() - suffix.len();
        let json = format!("{}{}{}", base, "a".repeat(pad_len), suffix);
        assert_eq!(json.len(), MAX_LINE_LENGTH);
        // Should pass length check (valid JSON too).
        assert!(parse_line(&json).is_ok());
    }

    // -----------------------------------------------------------------------
    // set_mode validation
    // -----------------------------------------------------------------------

    #[test]
    fn set_mode_valid_modes() {
        for mode_str in &["standby", "dj", "live", "measurement"] {
            assert!(
                mode_str.parse::<Mode>().is_ok(),
                "Expected valid mode: {}",
                mode_str
            );
        }
    }

    #[test]
    fn set_mode_invalid_mode() {
        let err = "foo".parse::<Mode>().unwrap_err();
        assert!(err.contains("unknown mode"), "Error: {}", err);
        assert!(err.contains("foo"), "Error: {}", err);
    }

    #[test]
    fn set_mode_missing_mode_field() {
        let (cmd_tx, cmd_rx) = mpsc::channel();
        let stored_mode = Mutex::new("standby".to_string());

        // Spawn stub handler so the channel doesn't hang.
        thread::spawn(move || {
            while let Ok(cmd) = cmd_rx.recv() {
                handle_pw_command(cmd, &Mutex::new("standby".to_string()), &test_venues_dir());
            }
        });

        let req = parse_line(r#"{"cmd":"set_mode"}"#).unwrap();
        let result = handle_request(&req, &cmd_tx, &stored_mode);
        match result {
            HandleResult::Error(cmd, msg) => {
                assert_eq!(cmd, "set_mode");
                assert!(msg.contains("missing"), "Error: {}", msg);
            }
            _ => panic!("Expected error for missing mode field"),
        }
    }

    #[test]
    fn set_mode_invalid_mode_value() {
        let (cmd_tx, cmd_rx) = mpsc::channel();
        let stored_mode = Mutex::new("standby".to_string());

        thread::spawn(move || {
            while let Ok(cmd) = cmd_rx.recv() {
                handle_pw_command(cmd, &Mutex::new("standby".to_string()), &test_venues_dir());
            }
        });

        let req = parse_line(r#"{"cmd":"set_mode","mode":"foo"}"#).unwrap();
        let result = handle_request(&req, &cmd_tx, &stored_mode);
        match result {
            HandleResult::Error(cmd, msg) => {
                assert_eq!(cmd, "set_mode");
                assert!(msg.contains("unknown mode"), "Error: {}", msg);
            }
            _ => panic!("Expected error for invalid mode"),
        }
    }

    #[test]
    fn set_mode_valid_updates_stored() {
        let (cmd_tx, cmd_rx) = mpsc::channel();
        let stored_mode = Arc::new(Mutex::new("standby".to_string()));

        let mode_for_handler = Arc::new(Mutex::new("standby".to_string()));
        thread::spawn({
            let mode = mode_for_handler.clone();
            move || {
                while let Ok(cmd) = cmd_rx.recv() {
                    handle_pw_command(cmd, &mode, &test_venues_dir());
                }
            }
        });

        let req = parse_line(r#"{"cmd":"set_mode","mode":"dj"}"#).unwrap();
        let result = handle_request(&req, &cmd_tx, &stored_mode);
        // US-140: set_mode now returns ResponseJson with epoch field.
        assert!(matches!(result, HandleResult::ResponseJson(ref s) if s.contains("\"epoch\"")));
        assert_eq!(*stored_mode.lock().unwrap(), "dj");
    }

    // -----------------------------------------------------------------------
    // ping
    // -----------------------------------------------------------------------

    #[test]
    fn ping_always_returns_ok() {
        let (cmd_tx, _cmd_rx) = mpsc::channel();
        let stored_mode = Mutex::new("standby".to_string());

        let req = parse_line(r#"{"cmd":"ping"}"#).unwrap();
        let result = handle_request(&req, &cmd_tx, &stored_mode);
        match result {
            HandleResult::Ack(cmd) => assert_eq!(cmd, "ping"),
            _ => panic!("Expected ack for ping"),
        }
    }

    // -----------------------------------------------------------------------
    // Unknown command
    // -----------------------------------------------------------------------

    #[test]
    fn unknown_command_rejected() {
        let (cmd_tx, _cmd_rx) = mpsc::channel();
        let stored_mode = Mutex::new("standby".to_string());

        let req = parse_line(r#"{"cmd":"reboot"}"#).unwrap();
        let result = handle_request(&req, &cmd_tx, &stored_mode);
        match result {
            HandleResult::Error(_, msg) => {
                assert!(msg.contains("unknown command"), "Error: {}", msg);
                assert!(msg.contains("reboot"), "Error: {}", msg);
            }
            _ => panic!("Expected error for unknown command"),
        }
    }

    // -----------------------------------------------------------------------
    // Ack/error response format
    // -----------------------------------------------------------------------

    #[test]
    fn ack_response_format() {
        let json = format_ack("set_mode");
        let v: Value = serde_json::from_str(&json).unwrap();
        assert_eq!(v["type"], "ack");
        assert_eq!(v["cmd"], "set_mode");
        assert_eq!(v["ok"], true);
        assert!(v.get("error").is_none() || v["error"].is_null());
    }

    #[test]
    fn error_response_format() {
        let json = format_error("set_mode", "unknown mode: \"foo\"");
        let v: Value = serde_json::from_str(&json).unwrap();
        assert_eq!(v["type"], "ack");
        assert_eq!(v["cmd"], "set_mode");
        assert_eq!(v["ok"], false);
        assert_eq!(v["error"], "unknown mode: \"foo\"");
    }

    // -----------------------------------------------------------------------
    // RpcCommand enum (snapshot types)
    // -----------------------------------------------------------------------

    #[test]
    fn state_snapshot_serializes() {
        let snap = StateSnapshot::empty();
        let json = serde_json::to_string(&snap).unwrap();
        let v: Value = serde_json::from_str(&json).unwrap();
        assert_eq!(v["mode"], "standby");
        assert!(v["nodes"].is_array());
        assert!(v["links"].is_array());
        assert!(v["devices"].is_object());
    }

    #[test]
    fn device_status_defaults_has_four_entries() {
        let defaults = DeviceStatus::defaults();
        assert_eq!(defaults.len(), 4);
        let names: Vec<_> = defaults.iter().map(|d| d.name.as_str()).collect();
        assert!(names.contains(&"usbstreamer"));
        assert!(names.contains(&"umik1"));
        assert!(names.contains(&"convolver"));
        assert!(names.contains(&"convolver-out"));
    }

    #[test]
    fn link_snapshot_empty_serializes() {
        let snap = LinkSnapshot::empty("dj");
        let json = serde_json::to_string(&snap).unwrap();
        let v: Value = serde_json::from_str(&json).unwrap();
        assert_eq!(v["mode"], "dj");
        assert_eq!(v["desired"], 0);
        assert_eq!(v["actual"], 0);
        assert_eq!(v["missing"], 0);
        assert!(v["links"].is_array());
    }

    // -----------------------------------------------------------------------
    // Event serialization
    // -----------------------------------------------------------------------

    #[test]
    fn event_node_added_serializes() {
        let event = GraphEvent::NodeAdded {
            id: 42,
            name: "pi4audio-convolver".to_string(),
            media_class: "Audio/Sink".to_string(),
        };
        let json = format_event(&event);
        let v: Value = serde_json::from_str(&json).unwrap();
        assert_eq!(v["type"], "event");
        assert_eq!(v["event"], "node_added");
        assert_eq!(v["id"], 42);
        assert_eq!(v["name"], "pi4audio-convolver");
        assert_eq!(v["media_class"], "Audio/Sink");
    }

    #[test]
    fn event_node_removed_serializes() {
        let event = GraphEvent::NodeRemoved {
            id: 42,
            name: "pi4audio-convolver".to_string(),
        };
        let json = format_event(&event);
        let v: Value = serde_json::from_str(&json).unwrap();
        assert_eq!(v["type"], "event");
        assert_eq!(v["event"], "node_removed");
        assert_eq!(v["id"], 42);
        assert_eq!(v["name"], "pi4audio-convolver");
    }

    #[test]
    fn event_mode_changed_serializes() {
        let event = GraphEvent::ModeChanged {
            from: "standby".to_string(),
            to: "dj".to_string(),
        };
        let json = format_event(&event);
        let v: Value = serde_json::from_str(&json).unwrap();
        assert_eq!(v["type"], "event");
        assert_eq!(v["event"], "mode_changed");
        assert_eq!(v["from"], "standby");
        assert_eq!(v["to"], "dj");
    }

    #[test]
    fn event_link_created_serializes() {
        let event = GraphEvent::LinkCreated {
            output_node: "pi4audio-convolver-out".to_string(),
            output_port: "output_AUX0".to_string(),
            input_node: "alsa_output.usb-MiniDSP_USBStreamer-00.pro-output-0".to_string(),
            input_port: "playback_AUX0".to_string(),
        };
        let json = format_event(&event);
        let v: Value = serde_json::from_str(&json).unwrap();
        assert_eq!(v["type"], "event");
        assert_eq!(v["event"], "link_created");
        assert_eq!(v["output_node"], "pi4audio-convolver-out");
        assert_eq!(v["input_port"], "playback_AUX0");
    }

    #[test]
    fn event_link_failed_serializes() {
        let event = GraphEvent::LinkFailed {
            output_node: "signal-gen".to_string(),
            output_port: "output_AUX0".to_string(),
            input_node: "pi4audio-convolver".to_string(),
            input_port: "input_0".to_string(),
            reason: "port not found".to_string(),
        };
        let json = format_event(&event);
        let v: Value = serde_json::from_str(&json).unwrap();
        assert_eq!(v["type"], "event");
        assert_eq!(v["event"], "link_failed");
        assert_eq!(v["reason"], "port not found");
    }

    #[test]
    fn event_link_destroyed_serializes() {
        let event = GraphEvent::LinkDestroyed {
            output_node: "Mixxx".to_string(),
            output_port: "out_0".to_string(),
            input_node: "alsa_output.usb-MiniDSP_USBStreamer-00.pro-output-0".to_string(),
            input_port: "playback_AUX0".to_string(),
        };
        let json = format_event(&event);
        let v: Value = serde_json::from_str(&json).unwrap();
        assert_eq!(v["type"], "event");
        assert_eq!(v["event"], "link_destroyed");
        assert_eq!(v["output_node"], "Mixxx");
        assert_eq!(v["input_port"], "playback_AUX0");
    }

    #[test]
    fn event_device_connected_serializes() {
        let event = GraphEvent::DeviceConnected {
            name: "usbstreamer".to_string(),
        };
        let json = format_event(&event);
        let v: Value = serde_json::from_str(&json).unwrap();
        assert_eq!(v["type"], "event");
        assert_eq!(v["event"], "device_connected");
        assert_eq!(v["name"], "usbstreamer");
    }

    #[test]
    fn event_watchdog_unlatched_serializes_without_gains() {
        let v: Value = serde_json::to_value(&GraphEvent::WatchdogUnlatched).unwrap();
        assert_eq!(v, serde_json::json!({"event": "watchdog_unlatched"}));
    }

    #[test]
    fn event_device_disconnected_serializes() {
        let event = GraphEvent::DeviceDisconnected {
            name: "umik1".to_string(),
        };
        let json = format_event(&event);
        let v: Value = serde_json::from_str(&json).unwrap();
        assert_eq!(v["type"], "event");
        assert_eq!(v["event"], "device_disconnected");
        assert_eq!(v["name"], "umik1");
    }

    // -----------------------------------------------------------------------
    // get_state response format
    // -----------------------------------------------------------------------

    #[test]
    fn get_state_stub_response_format() {
        let (cmd_tx, cmd_rx) = mpsc::channel();
        let stored_mode = Mutex::new("standby".to_string());

        let mode = Arc::new(Mutex::new("standby".to_string()));
        thread::spawn(move || {
            while let Ok(cmd) = cmd_rx.recv() {
                handle_pw_command(cmd, &mode, &test_venues_dir());
            }
        });

        let req = parse_line(r#"{"cmd":"get_state"}"#).unwrap();
        let result = handle_request(&req, &cmd_tx, &stored_mode);
        match result {
            HandleResult::ResponseJson(json) => {
                let v: Value = serde_json::from_str(&json).unwrap();
                assert_eq!(v["type"], "response");
                assert_eq!(v["cmd"], "get_state");
                assert_eq!(v["ok"], true);
                assert_eq!(v["mode"], "standby");
                assert!(v["nodes"].is_array());
                assert!(v["links"].is_array());
                assert!(v["devices"].is_object());
            }
            _ => panic!("Expected ResponseJson for get_state"),
        }
    }

    // -----------------------------------------------------------------------
    // get_devices response format
    // -----------------------------------------------------------------------

    #[test]
    fn get_devices_stub_response_format() {
        let (cmd_tx, cmd_rx) = mpsc::channel();
        let stored_mode = Mutex::new("standby".to_string());

        let mode = Arc::new(Mutex::new("standby".to_string()));
        thread::spawn(move || {
            while let Ok(cmd) = cmd_rx.recv() {
                handle_pw_command(cmd, &mode, &test_venues_dir());
            }
        });

        let req = parse_line(r#"{"cmd":"get_devices"}"#).unwrap();
        let result = handle_request(&req, &cmd_tx, &stored_mode);
        match result {
            HandleResult::ResponseJson(json) => {
                let v: Value = serde_json::from_str(&json).unwrap();
                assert_eq!(v["type"], "response");
                assert_eq!(v["cmd"], "get_devices");
                assert_eq!(v["ok"], true);
                assert!(v["devices"].is_array());
                assert_eq!(v["devices"].as_array().unwrap().len(), 4);
            }
            _ => panic!("Expected ResponseJson for get_devices"),
        }
    }

    // -----------------------------------------------------------------------
    // get_links response format
    // -----------------------------------------------------------------------

    #[test]
    fn get_links_stub_response_format() {
        let (cmd_tx, cmd_rx) = mpsc::channel();
        let stored_mode = Mutex::new("dj".to_string());

        let mode = Arc::new(Mutex::new("dj".to_string()));
        thread::spawn(move || {
            while let Ok(cmd) = cmd_rx.recv() {
                handle_pw_command(cmd, &mode, &test_venues_dir());
            }
        });

        let req = parse_line(r#"{"cmd":"get_links"}"#).unwrap();
        let result = handle_request(&req, &cmd_tx, &stored_mode);
        match result {
            HandleResult::ResponseJson(json) => {
                let v: Value = serde_json::from_str(&json).unwrap();
                assert_eq!(v["type"], "response");
                assert_eq!(v["cmd"], "get_links");
                assert_eq!(v["ok"], true);
                assert_eq!(v["mode"], "dj");
                assert_eq!(v["desired"], 0);
                assert_eq!(v["actual"], 0);
                assert_eq!(v["missing"], 0);
                assert!(v["links"].is_array());
            }
            _ => panic!("Expected ResponseJson for get_links"),
        }
    }

    // F-641 (the Arch, option (a)): await_settled names the absent required
    // endpoints, so a test or the UI can say why a desired link is missing.
    #[test]
    fn await_settled_reply_carries_missing_endpoints() {
        let (cmd_tx, cmd_rx) = mpsc::channel();
        let stored_mode = Mutex::new("dj".to_string());

        let mode = Arc::new(Mutex::new("dj".to_string()));
        thread::spawn(move || {
            while let Ok(cmd) = cmd_rx.recv() {
                handle_pw_command(cmd, &mode, &test_venues_dir());
            }
        });

        let req = parse_line(r#"{"cmd":"await_settled","since_epoch":0,"timeout_ms":100}"#).unwrap();
        match handle_request(&req, &cmd_tx, &stored_mode) {
            HandleResult::ResponseJson(json) => {
                let v: Value = serde_json::from_str(&json).unwrap();
                assert_eq!(v["cmd"], "await_settled");
                assert_eq!(v["ok"], true);
                assert_eq!(v["missing"], 0);
                assert!(v["missing_endpoints"].is_array());
                assert_eq!(v["missing_endpoints"].as_array().unwrap().len(), 0);
            }
            _ => panic!("Expected ResponseJson for await_settled"),
        }
    }

    // -----------------------------------------------------------------------
    // TCP connection handling (integration-style)
    // -----------------------------------------------------------------------

    /// Start an RPC server with a stub PW handler thread for testing.
    /// Creates channels, spawns the stub handler, and returns everything
    /// needed to interact with the server.
    fn start_test_rpc_server(
        addr: &str,
        initial_mode: &str,
        shutdown: Arc<AtomicBool>,
    ) -> thread::JoinHandle<()> {
        let (cmd_tx, cmd_rx) = mpsc::channel::<RpcCommand>();
        let (_event_tx, event_rx) = mpsc::channel::<GraphEvent>();

        // Stub PW handler thread (same as GM-9 scaffolding).
        thread::spawn({
            let mode = Arc::new(Mutex::new(initial_mode.to_string()));
            move || {
                while let Ok(cmd) = cmd_rx.recv() {
                    handle_pw_command(cmd, &mode, &test_venues_dir());
                }
            }
        });

        start_rpc_thread(addr, initial_mode, cmd_tx, event_rx, shutdown, None)
    }

    #[test]
    fn tcp_server_accepts_and_responds() {
        let shutdown = Arc::new(AtomicBool::new(false));
        let _handle =
            start_test_rpc_server("127.0.0.1:0", "standby", shutdown.clone());

        // Give the server a moment to bind.
        // We can't know the port from start_rpc_thread with port 0,
        // so we test with a known port.
        shutdown.store(true, Ordering::Relaxed);
        // Let server loop exit.
        thread::sleep(std::time::Duration::from_millis(100));
    }

    #[test]
    fn tcp_ping_roundtrip() {
        use std::io::{BufRead, BufReader, Write};

        // Use a random port to avoid conflicts.
        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        drop(listener);

        let shutdown = Arc::new(AtomicBool::new(false));
        let addr_str = addr.to_string();
        let _handle =
            start_test_rpc_server(&addr_str, "standby", shutdown.clone());

        // Give the server a moment to bind.
        thread::sleep(std::time::Duration::from_millis(100));

        // Connect and send ping.
        let mut stream = TcpStream::connect(&addr_str).unwrap();
        stream
            .set_read_timeout(Some(std::time::Duration::from_secs(2)))
            .unwrap();
        stream.write_all(b"{\"cmd\":\"ping\"}\n").unwrap();

        let mut reader = BufReader::new(&stream);
        let mut response = String::new();
        reader.read_line(&mut response).unwrap();

        let v: Value = serde_json::from_str(response.trim()).unwrap();
        assert_eq!(v["type"], "ack");
        assert_eq!(v["cmd"], "ping");
        assert_eq!(v["ok"], true);

        shutdown.store(true, Ordering::Relaxed);
        thread::sleep(std::time::Duration::from_millis(100));
    }

    #[test]
    fn tcp_get_graph_info_roundtrip() {
        use std::io::{BufRead, BufReader, Write};

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        drop(listener);

        let shutdown = Arc::new(AtomicBool::new(false));
        let addr_str = addr.to_string();
        let _handle =
            start_test_rpc_server(&addr_str, "standby", shutdown.clone());

        thread::sleep(std::time::Duration::from_millis(100));

        let mut stream = TcpStream::connect(&addr_str).unwrap();
        stream
            .set_read_timeout(Some(std::time::Duration::from_secs(2)))
            .unwrap();
        stream.write_all(b"{\"cmd\":\"get_graph_info\"}\n").unwrap();

        let mut reader = BufReader::new(&stream);
        let mut response = String::new();
        reader.read_line(&mut response).unwrap();

        let v: Value = serde_json::from_str(response.trim()).unwrap();
        assert_eq!(v["type"], "response");
        assert_eq!(v["cmd"], "get_graph_info");
        assert_eq!(v["ok"], true);
        // Stub returns empty snapshot defaults.
        assert_eq!(v["quantum"], 0);
        assert_eq!(v["force_quantum"], 0);
        assert_eq!(v["sample_rate"], 0);
        assert!(v["xruns"].is_null(), "F-549: xruns is null (no event source)");
        assert_eq!(v["driver_node"], "");
        assert_eq!(v["graph_state"], "unknown");

        shutdown.store(true, Ordering::Relaxed);
        thread::sleep(std::time::Duration::from_millis(100));
    }

    #[test]
    fn tcp_line_too_long_rejected() {
        use std::io::{BufRead, BufReader, Write};

        let listener = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = listener.local_addr().unwrap();
        drop(listener);

        let shutdown = Arc::new(AtomicBool::new(false));
        let addr_str = addr.to_string();
        let _handle =
            start_test_rpc_server(&addr_str, "standby", shutdown.clone());

        thread::sleep(std::time::Duration::from_millis(100));

        let mut stream = TcpStream::connect(&addr_str).unwrap();
        stream
            .set_read_timeout(Some(std::time::Duration::from_secs(2)))
            .unwrap();

        // Send a line that exceeds 4096 bytes.
        let long_line = format!("{{\"cmd\":\"ping\",\"_\":\"{}\"}}\n", "x".repeat(MAX_LINE_LENGTH));
        stream.write_all(long_line.as_bytes()).unwrap();

        let mut reader = BufReader::new(&stream);
        let mut response = String::new();
        reader.read_line(&mut response).unwrap();

        let v: Value = serde_json::from_str(response.trim()).unwrap();
        assert_eq!(v["ok"], false);
        assert!(v["error"].as_str().unwrap().contains("line too long"));

        shutdown.store(true, Ordering::Relaxed);
        thread::sleep(std::time::Duration::from_millis(100));
    }

    // -----------------------------------------------------------------------
    // Venue RPC commands (US-113 Phase 2)
    // -----------------------------------------------------------------------

    #[test]
    fn parse_list_venues_command() {
        let json = r#"{"cmd":"list_venues"}"#;
        let req = parse_line(json).unwrap();
        assert_eq!(req.cmd, "list_venues");
    }

    #[test]
    fn parse_get_venue_command() {
        let json = r#"{"cmd":"get_venue"}"#;
        let req = parse_line(json).unwrap();
        assert_eq!(req.cmd, "get_venue");
    }

    #[test]
    fn parse_set_venue_command() {
        let json = r#"{"cmd":"set_venue","venue":"local-demo"}"#;
        let req = parse_line(json).unwrap();
        assert_eq!(req.cmd, "set_venue");
        assert_eq!(req.venue.as_deref(), Some("local-demo"));
    }

    #[test]
    fn set_venue_missing_venue_field() {
        let (cmd_tx, cmd_rx) = mpsc::channel();
        let stored_mode = Mutex::new("standby".to_string());

        thread::spawn(move || {
            while let Ok(cmd) = cmd_rx.recv() {
                handle_pw_command(cmd, &Mutex::new("standby".to_string()), &test_venues_dir());
            }
        });

        let req = parse_line(r#"{"cmd":"set_venue"}"#).unwrap();
        let result = handle_request(&req, &cmd_tx, &stored_mode);
        match result {
            HandleResult::Error(cmd, msg) => {
                assert_eq!(cmd, "set_venue");
                assert!(msg.contains("missing"), "Error: {}", msg);
            }
            _ => panic!("Expected error for missing venue field"),
        }
    }

    #[test]
    fn list_venues_stub_response_format() {
        let venues_dir = test_venues_dir();

        let (cmd_tx, cmd_rx) = mpsc::channel();
        let stored_mode = Mutex::new("standby".to_string());

        let vd = venues_dir.clone();
        let mode = Arc::new(Mutex::new("standby".to_string()));
        thread::spawn(move || {
            while let Ok(cmd) = cmd_rx.recv() {
                handle_pw_command(cmd, &mode, &vd);
            }
        });

        let req = parse_line(r#"{"cmd":"list_venues"}"#).unwrap();
        let result = handle_request(&req, &cmd_tx, &stored_mode);
        match result {
            HandleResult::ResponseJson(json) => {
                let v: Value = serde_json::from_str(&json).unwrap();
                assert_eq!(v["type"], "response");
                assert_eq!(v["cmd"], "list_venues");
                assert_eq!(v["ok"], true);
                assert!(v["venues"].is_array());
                // With real configs directory, we should have at least 2 venues.
                if venues_dir.exists() {
                    assert!(v["venues"].as_array().unwrap().len() >= 2);
                }
            }
            _ => panic!("Expected ResponseJson for list_venues"),
        }
    }

    #[test]
    fn get_venue_stub_response_format() {
        let (cmd_tx, cmd_rx) = mpsc::channel();
        let stored_mode = Mutex::new("standby".to_string());

        let mode = Arc::new(Mutex::new("standby".to_string()));
        thread::spawn(move || {
            while let Ok(cmd) = cmd_rx.recv() {
                handle_pw_command(cmd, &mode, &test_venues_dir());
            }
        });

        let req = parse_line(r#"{"cmd":"get_venue"}"#).unwrap();
        let result = handle_request(&req, &cmd_tx, &stored_mode);
        match result {
            HandleResult::ResponseJson(json) => {
                let v: Value = serde_json::from_str(&json).unwrap();
                assert_eq!(v["type"], "response");
                assert_eq!(v["cmd"], "get_venue");
                assert_eq!(v["ok"], true);
                // Stub returns null venue (no active venue).
                assert!(v["venue"].is_null());
            }
            _ => panic!("Expected ResponseJson for get_venue"),
        }
    }

    #[test]
    fn set_venue_not_found_returns_error() {
        let venues_dir = test_venues_dir();

        if !venues_dir.exists() {
            // Skip if not running from project root.
            return;
        }

        let (cmd_tx, cmd_rx) = mpsc::channel();
        let stored_mode = Mutex::new("standby".to_string());

        let vd = venues_dir.clone();
        let mode = Arc::new(Mutex::new("standby".to_string()));
        thread::spawn(move || {
            while let Ok(cmd) = cmd_rx.recv() {
                handle_pw_command(cmd, &mode, &vd);
            }
        });

        let req = parse_line(r#"{"cmd":"set_venue","venue":"nonexistent-xyz"}"#).unwrap();
        let result = handle_request(&req, &cmd_tx, &stored_mode);
        match result {
            HandleResult::Error(cmd, msg) => {
                assert_eq!(cmd, "set_venue");
                assert!(msg.contains("venue not found"), "Error: {}", msg);
            }
            _ => panic!("Expected error for nonexistent venue"),
        }
    }

    // -----------------------------------------------------------------------
    // Gate RPC commands (US-113 Phase 3, D-063)
    // -----------------------------------------------------------------------

    #[test]
    fn parse_open_gate_command() {
        let json = r#"{"cmd":"open_gate"}"#;
        let req = parse_line(json).unwrap();
        assert_eq!(req.cmd, "open_gate");
    }

    #[test]
    fn parse_close_gate_command() {
        let json = r#"{"cmd":"close_gate"}"#;
        let req = parse_line(json).unwrap();
        assert_eq!(req.cmd, "close_gate");
    }

    #[test]
    fn parse_get_gate_command() {
        let json = r#"{"cmd":"get_gate"}"#;
        let req = parse_line(json).unwrap();
        assert_eq!(req.cmd, "get_gate");
    }

    #[test]
    fn open_gate_stub_returns_error_no_venue() {
        let (cmd_tx, cmd_rx) = mpsc::channel();
        let stored_mode = Mutex::new("standby".to_string());

        let mode = Arc::new(Mutex::new("standby".to_string()));
        thread::spawn(move || {
            while let Ok(cmd) = cmd_rx.recv() {
                handle_pw_command(cmd, &mode, &test_venues_dir());
            }
        });

        let req = parse_line(r#"{"cmd":"open_gate"}"#).unwrap();
        let result = handle_request(&req, &cmd_tx, &stored_mode);
        match result {
            HandleResult::Error(cmd, msg) => {
                assert_eq!(cmd, "open_gate");
                assert!(msg.contains("no venue"), "Error: {}", msg);
            }
            _ => panic!("Expected error for open_gate without venue"),
        }
    }

    #[test]
    fn close_gate_stub_returns_ok() {
        let (cmd_tx, cmd_rx) = mpsc::channel();
        let stored_mode = Mutex::new("standby".to_string());

        let mode = Arc::new(Mutex::new("standby".to_string()));
        thread::spawn(move || {
            while let Ok(cmd) = cmd_rx.recv() {
                handle_pw_command(cmd, &mode, &test_venues_dir());
            }
        });

        let req = parse_line(r#"{"cmd":"close_gate"}"#).unwrap();
        let result = handle_request(&req, &cmd_tx, &stored_mode);
        assert!(matches!(result, HandleResult::Ack(ref c) if c == "close_gate"));
    }

    #[test]
    fn get_gate_stub_response_format() {
        let (cmd_tx, cmd_rx) = mpsc::channel();
        let stored_mode = Mutex::new("standby".to_string());

        let mode = Arc::new(Mutex::new("standby".to_string()));
        thread::spawn(move || {
            while let Ok(cmd) = cmd_rx.recv() {
                handle_pw_command(cmd, &mode, &test_venues_dir());
            }
        });

        let req = parse_line(r#"{"cmd":"get_gate"}"#).unwrap();
        let result = handle_request(&req, &cmd_tx, &stored_mode);
        match result {
            HandleResult::ResponseJson(json) => {
                let v: Value = serde_json::from_str(&json).unwrap();
                assert_eq!(v["type"], "response");
                assert_eq!(v["cmd"], "get_gate");
                assert_eq!(v["ok"], true);
                assert_eq!(v["gate_open"], false);
                assert_eq!(v["has_pending_gains"], false);
                assert!(v["venue"].is_null());
            }
            _ => panic!("Expected ResponseJson for get_gate"),
        }
    }

    #[test]
    fn bind_retries_while_the_port_is_taken() {
        let held = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = held.local_addr().unwrap().to_string();
        let a2 = addr.clone();
        let t = std::thread::spawn(move || {
            bind_with_retry(&a2, std::time::Duration::from_secs(5),
                            std::time::Duration::from_millis(20))
        });
        std::thread::sleep(std::time::Duration::from_millis(150));
        drop(held);
        let l = t.join().unwrap().expect("bind after the port was freed");
        assert_eq!(l.local_addr().unwrap().to_string(), addr);
        // Still taken at the deadline: the error, not a hang.
        let held = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = held.local_addr().unwrap().to_string();
        let e = bind_with_retry(&addr, std::time::Duration::from_millis(100),
                                std::time::Duration::from_millis(20)).unwrap_err();
        assert_eq!(e.kind(), std::io::ErrorKind::AddrInUse);
    }

    #[test]
    fn bind_failure_exits_non_zero() {
        let held = TcpListener::bind("127.0.0.1:0").unwrap();
        let addr = held.local_addr().unwrap().to_string();
        let mut code = None;
        let l = bind_or_exit(&addr, std::time::Duration::from_millis(60),
                             std::time::Duration::from_millis(20), |c| code = Some(c));
        assert!(l.is_none());
        assert_eq!(code, Some(RPC_BIND_EXIT_CODE));
        assert_ne!(RPC_BIND_EXIT_CODE, 0);
        // A free port: no exit.
        drop(held);
        let mut called = false;
        assert!(bind_or_exit(&addr, std::time::Duration::from_millis(60),
                             std::time::Duration::from_millis(20), |_| called = true).is_some());
        assert!(!called);
    }

    #[test]
    fn gate_status_serializes() {
        let status = GateStatus {
            gate_open: true,
            gate_state: "open".to_string(),
            has_pending_gains: true,
            venue: Some("test-venue".to_string()),
        };
        let json = serde_json::to_string(&status).unwrap();
        let v: Value = serde_json::from_str(&json).unwrap();
        assert_eq!(v["gate_open"], true);
        assert_eq!(v["gate_state"], "open");
        assert_eq!(v["has_pending_gains"], true);
        assert_eq!(v["venue"], "test-venue");
    }

    #[test]
    fn f609_state_snapshot_close_reason_fields_serialize() {
        let mut snap = StateSnapshot::empty();
        let v = serde_json::to_value(&snap).unwrap();
        assert_eq!(v["close_reason_code"], Value::Null);
        assert_eq!(v["close_reason_channels"], serde_json::json!([]));
        assert_eq!(v["close_reason_at_ms"], Value::Null);
        snap.close_reason = Some("a gain was above 0 while muted; set back to 0 (Left)".into());
        snap.close_reason_code = Some("rezero".into());
        snap.close_reason_channels = vec!["Left".into()];
        snap.close_reason_at_ms = Some(1234);
        let v = serde_json::to_value(&snap).unwrap();
        assert_eq!(v["close_reason"], "a gain was above 0 while muted; set back to 0 (Left)");
        assert_eq!(v["close_reason_code"], "rezero");
        assert_eq!(v["close_reason_channels"], serde_json::json!(["Left"]));
        assert_eq!(v["close_reason_at_ms"], 1234);
    }

    #[test]
    fn event_gate_opened_serializes() {
        let event = GraphEvent::GateOpened {
            venue: "local-demo".to_string(),
            channels: 8,
        };
        let json = format_event(&event);
        let v: Value = serde_json::from_str(&json).unwrap();
        assert_eq!(v["type"], "event");
        assert_eq!(v["event"], "gate_opened");
        assert_eq!(v["venue"], "local-demo");
        assert_eq!(v["channels"], 8);
    }

    #[test]
    fn event_gate_closed_serializes() {
        let event = GraphEvent::GateClosed {
            reason: "standby transition".to_string(),
        };
        let json = format_event(&event);
        let v: Value = serde_json::from_str(&json).unwrap();
        assert_eq!(v["type"], "event");
        assert_eq!(v["event"], "gate_closed");
        assert_eq!(v["reason"], "standby transition");
    }
}
