//! pi4audio-graph-manager — sole PipeWire session manager for the audio
//! workstation.
//!
//! Manages the complete PW audio graph: registry listening, node/port/link
//! tracking, declarative routing table, and link creation/destruction.
//! Replaces WirePlumber for all application routing (D-039).
//!
//! ## Architecture (D-039, D-040)
//!
//! - GraphManager is a daemon subsystem, not a web UI component.
//! - It is the sole PW session manager — no WirePlumber.
//! - PipeWire handles device nodes, audio processing, and clocking.
//! - GraphManager handles everything above: link topology, mode
//!   transitions, component lifecycle, device monitoring.
//!
//! ## Thread model
//!
//! 1. **Main thread** — PipeWire main loop (registry events, link
//!    management, shutdown timer)
//! 2. **RPC thread** — TCP listener (port 4002), JSON protocol,
//!    state queries, mode transition requests
//!
//! ## Modules
//!
//! - `graph` — Node/port/link tracking data structures
//! - `routing` — Declarative routing table (mode → desired links)
//! - `registry` — PW registry listener (push-based graph awareness)
//! - `reconcile` — Reconciliation engine (diff desired vs actual → actions)
//! - `lifecycle` — Component health observer (derive health from graph state)
//! - `watchdog` — Safety mute watchdog (T-044-4, latches mute on node loss)
//! - `rpc` — TCP JSON-RPC server (port 4002), cross-thread commands

// Pure-logic modules — compile on all platforms.
mod gain_integrity;
mod gate_zero;
mod limiter_guard;
mod open_guard;
mod wav_audio;
mod subproc;
mod graph;
mod lifecycle;
mod link_audit;
mod reconcile;
mod routing;
mod rpc;
mod venue;
mod watchdog;

// PipeWire registry listener — Linux only (needs libpipewire).
#[cfg(feature = "pipewire-backend")]
mod registry;

// Common imports (always compiled).
use std::sync::atomic::{AtomicBool, Ordering};
use std::sync::Arc;

use clap::Parser;
use log::info;

use routing::{MixxxPorts, Mode, SpeakerLayout};

// ---------------------------------------------------------------------------
// CLI
// ---------------------------------------------------------------------------

/// PipeWire graph manager for the Pi audio workstation.
///
/// Manages all application routing as the sole PW session manager.
/// Connects to PipeWire, tracks the audio graph, and creates/destroys
/// links according to the active operating mode.
#[derive(Parser, Debug)]
#[command(name = "pi4audio-graph-manager")]
#[command(about = "PipeWire graph manager — sole session manager for Pi audio workstation")]
struct Args {
    /// RPC listen address (JSON-RPC over TCP).
    #[arg(long, default_value = "tcp:127.0.0.1:4002")]
    listen: String,

    /// Initial operating mode.
    #[arg(long, default_value = "standby")]
    mode: String,

    /// Log level (RUST_LOG format).
    #[arg(long, default_value = "info")]
    log_level: String,

    /// Number of speaker output channels (e.g. 4 for 2-way, 6 for 3-way stereo).
    #[arg(long, default_value = "4")]
    speaker_channels: u32,

    /// Comma-separated list of 1-based sub channel numbers (e.g. "3,4" or "1,2").
    #[arg(long, default_value = "3,4")]
    sub_channels: String,

    /// Mixxx output port naming (WS-B): "jack" = Mixxx 2.5 under pw-jack
    /// (out_N), "native" = Mixxx's native PipeWire backend (Main:FL/FR,
    /// Headphones:FL/FR).
    #[arg(long, default_value = "jack")]
    mixxx_ports: String,

    /// Per-speaker limiter ceilings record (AE limiter r4). When given, GM
    /// refuses open_gate unless every recorded limiter is in the running
    /// convolver with the recorded settings (limiter_guard.rs).
    #[arg(long)]
    limiter_record: Option<String>,

    /// F-581 coefficient store (/var/lib/mugge/coeffs). With --limiter-record,
    /// open_gate also checks the loaded generation (Arch d5131c54 G1/G2).
    #[arg(long)]
    coeffs_dir: Option<String>,

    /// The marker PipeWire writes at start: the generation it loaded.
    #[arg(long)]
    coeffs_loaded: Option<String>,

    /// DEV STACKS ONLY (F-348, AE N1): allow open_gate without a limiter
    /// record and coefficient store. Without this flag a GM started without
    /// them refuses every open_gate. The Pi never passes it (graph-manager.nix
    /// always passes --limiter-record + --coeffs-*; board-guard asserts both
    /// and the absence of this flag).
    #[arg(long)]
    no_limiter_guard: bool,

    /// Write the actual bound port to this file after binding.
    /// Used by orchestration scripts when --listen uses port 0.
    #[arg(long)]
    port_file: Option<String>,
}


/// Parse and validate the listen address, stripping optional "tcp:" prefix.
///
/// # Security (SEC-GM-01)
///
/// Only loopback addresses are permitted. Binding to a non-loopback address
/// would expose the unauthenticated RPC interface to the venue network,
/// allowing anyone on the LAN to change operating modes, create/destroy
/// links, and disrupt a live performance.
fn parse_listen_addr(addr: &str) -> Result<String, String> {
    let stripped = addr.strip_prefix("tcp:").unwrap_or(addr);

    // Extract the host portion (everything before the last ':port').
    let host = match stripped.rsplit_once(':') {
        Some((h, _port)) => h,
        None => stripped,
    };

    // Allow IPv6 bracket notation: [::1]:4002 → ::1
    let host_bare = host.strip_prefix('[').and_then(|h| h.strip_suffix(']')).unwrap_or(host);

    match host_bare {
        "127.0.0.1" | "::1" | "localhost" => Ok(stripped.to_string()),
        _ => Err(format!(
            "SEC-GM-01: refusing to bind to non-loopback address '{}'. \
             Only 127.0.0.1, ::1, and localhost are permitted.",
            stripped,
        )),
    }
}

// ---------------------------------------------------------------------------
// PipeWire main loop (Linux only — requires pipewire-backend feature)
// ---------------------------------------------------------------------------

/// Run the PipeWire main loop with registry listener, graph tracking,
/// and RPC command processing.
///
/// This function blocks until the shutdown flag is set.
///
/// # Arguments
/// * `initial_mode` — Starting operating mode.
/// * `cmd_rx` — Receives `RpcCommand` from the RPC thread.
/// * `event_tx` — Sends `GraphEvent` push events to the RPC thread.
/// * `shutdown` — Shared flag set by signal handlers.
#[cfg(feature = "pipewire-backend")]
fn run_pipewire(
    initial_mode: Mode,
    speaker_layout: SpeakerLayout,
    mixxx_ports: MixxxPorts,
    limiter_record: Option<Result<limiter_guard::LimiterRecord, String>>,
    coeffs: Option<(std::path::PathBuf, std::path::PathBuf)>,
    cmd_rx: std::sync::mpsc::Receiver<rpc::RpcCommand>,
    event_tx: std::sync::mpsc::Sender<rpc::GraphEvent>,
    shutdown: Arc<AtomicBool>,
) {
    use std::cell::RefCell;
    use std::rc::Rc;
    use std::time::Duration;

    use gain_integrity::GainIntegrityCheck;
    use graph::GraphState;
    use lifecycle::ComponentRegistry;
    use routing::RoutingTable;
    use watchdog::Watchdog;

    pipewire::init();

    let mainloop = pipewire::main_loop::MainLoop::new(None)
        .expect("Failed to create PipeWire main loop");
    let context = pipewire::context::Context::new(&mainloop)
        .expect("Failed to create PipeWire context");
    let core = context
        .connect(None)
        .expect("Failed to connect to PipeWire daemon");

    // Graph state — shared between registry listener callbacks.
    // Both closures run on the PW main loop thread, so Rc<RefCell<>> is safe.
    let graph = Rc::new(RefCell::new(GraphState::new()));

    // Build the routing table from the speaker layout.
    info!(
        "Speaker layout: {} channels, subs {:?}, stereo mains {:?}",
        speaker_layout.num_speaker_channels, speaker_layout.sub_channels, speaker_layout.stereo_main_channels,
    );
    let routing_table = Rc::new(RoutingTable::production_for_with(speaker_layout, mixxx_ports));
    info!("Routing table loaded ({} modes)", Mode::ALL.len());

    // Current mode — shared so RPC can update it for mode transitions.
    let current_mode = Rc::new(RefCell::new(initial_mode));
    info!("Initial mode: {}", initial_mode);

    // Component health registry — tracks health of managed components
    // by observing node presence/absence in the PW registry.
    let component_registry = Rc::new(RefCell::new(ComponentRegistry::production()));
    info!(
        "Component registry loaded ({} components)",
        component_registry.borrow().len(),
    );

    // Safety watchdog — monitors critical audio nodes and latches a
    // safety mute if any disappear (T-044-4).
    let watchdog_state = Rc::new(RefCell::new(Watchdog::new()));
    info!("Safety watchdog initialized (monitoring {} nodes)", watchdog::MONITORED_NODES.len());

    // Gain integrity check — periodic Mult <= 1.0 verification (T-044-5).
    let gain_integrity_state = Rc::new(RefCell::new(GainIntegrityCheck::new()));
    info!("Gain integrity check initialized (checking {} gain params)", watchdog::GAIN_PARAM_NAMES.len());

    // Graph info cache — quantum, sample rate (Phase 2a). F-549 R2: filled
    // from the settings metadata events (below); xruns are null (no event
    // source in pipewire-rs 0.8). RPC returns cached values.
    let graph_info_cache = Rc::new(RefCell::new(rpc::GraphInfoSnapshot::empty()));
    info!("Graph info cache initialized");

    // Resolve directory paths once at startup (F-256: avoid per-call env reads).
    let resolved_state_dir = venue::state_dir();
    let resolved_venues_dir = venue::venues_dir();

    // Active venue name and pending gains.
    // US-123: restore the persisted venue; US-113: else the opt-in default.
    // A venue whose profile does not load is not active (F-465).
    let startup = venue::resolve_startup_venue(
        &resolved_venues_dir,
        &resolved_state_dir,
        venue::default_venue_from_env().as_deref(),
    );
    let active_venue: Rc<RefCell<Option<String>>> = Rc::new(RefCell::new(startup.active_venue));

    // D-063 audio gate state: all gains start at 0.0, gate closed.
    // Gate must be explicitly opened via `open_gate` RPC after loading a venue.
    let gate_open: Rc<RefCell<bool>> = Rc::new(RefCell::new(startup.gate_open));
    let pending_gains: Rc<RefCell<Vec<(String, f64)>>> = Rc::new(RefCell::new(startup.pending_gains));
    // F-320 E c1: the convolver may still carry an open gate's gains after
    // a GM-only restart, so the gate is "unknown" until GM has zeroed and
    // read back all 8 gains (the gate-zero timer below).
    let gate_zero: Rc<RefCell<gate_zero::GateZero>> =
        Rc::new(RefCell::new(gate_zero::GateZero::new()));
    // UX r2 b8717e63 indicators: the last limiter guard result (the 30-s
    // check and every open_gate); None until the first check.
    let limiter_check: Rc<RefCell<Option<Result<(), String>>>> = Rc::new(RefCell::new(None));
    // F-320 E c2 (AE): the reason GM last closed the gate on its own.
    let close_reason: Rc<RefCell<Option<gate_zero::CloseReason>>> = Rc::new(RefCell::new(None));
    // F-348: an open_gate waiting for its read-back; the generation whose
    // limits were last applied or checked (the indicators' ceilings).
    let pending_open: Rc<RefCell<Option<PendingOpen>>> = Rc::new(RefCell::new(None));
    let limiter_gen: Rc<RefCell<Option<open_guard::Generation>>> = Rc::new(RefCell::new(None));
    // F-348 (Arch): what GM last wrote at open_gate, with the convolver node
    // id it went to; the 30-s check compares the running values with it (a
    // new node = the conf's boot values again).
    let last_writes: Rc<RefCell<Option<(u32, Vec<open_guard::Write>)>>> = Rc::new(RefCell::new(None));

    // US-140: Settlement epoch counters (deterministic reconciler settlement).
    // Both live on the PW main loop thread — Cell<u64> is sufficient (no sync needed).
    // reconcile_epoch: increments each time reconcile produces non-empty actions.
    // settled_epoch: set to reconcile_epoch when reconcile produces zero actions.
    let reconcile_epoch: Rc<std::cell::Cell<u64>> = Rc::new(std::cell::Cell::new(0));
    let settled_epoch: Rc<std::cell::Cell<u64>> = Rc::new(std::cell::Cell::new(0));

    // US-140: Pending settlement waiters (await_settled RPC).
    // Checked by the settlement timer on the PW main loop thread.
    let pending_waiters: Rc<RefCell<Vec<rpc::PendingSettlementWaiter>>> =
        Rc::new(RefCell::new(Vec::new()));

    // Created link proxies — must be kept alive for links to persist.
    // Keyed by (output_port_id, input_port_id).
    let link_proxies: Rc<RefCell<std::collections::HashMap<(u32, u32), pipewire::link::Link>>> =
        Rc::new(RefCell::new(std::collections::HashMap::new()));

    // Register registry listener (push-based graph awareness).
    // After every graph state change, reconciliation runs automatically,
    // component health is re-evaluated, and the safety watchdog is checked.
    // Pass core, event_tx, link_proxies, component_registry, and watchdog.
    let (_registry, _registry_listener, reg_handle) =
        registry::register_graph_listener(
            &core,
            graph.clone(),
            routing_table.clone(),
            current_mode.clone(),
            event_tx.clone(),
            link_proxies.clone(),
            component_registry.clone(),
            watchdog_state.clone(),
            gate_open.clone(),
            reconcile_epoch.clone(),
            settled_epoch.clone(),
        );
    info!("PipeWire registry listener registered (reconciliation + lifecycle + watchdog wired)");

    // US-123 / F-249: Set quantum on startup to match initial mode.
    // Previously only called during mode transitions, leaving quantum unset
    // at boot (reported as F-249).
    if let Some(q) = set_quantum_for_mode(initial_mode) {
        graph_info_cache.borrow_mut().record_force_quantum(q);
    }

    // Shutdown timer: poll the AtomicBool every 100ms and quit the PW loop.
    let mainloop_ptr = mainloop.as_raw_ptr();
    let _shutdown_timer = mainloop.loop_().add_timer({
        let shutdown = shutdown.clone();
        let graph = graph.clone();
        move |_expirations| {
            if shutdown.load(Ordering::Relaxed) {
                let g = graph.borrow();
                info!(
                    "Shutdown: tracked {} nodes, {} ports, {} links",
                    g.node_count(),
                    g.port_count(),
                    g.link_count(),
                );
                info!("Shutdown signal received, quitting PipeWire main loop");
                unsafe {
                    pipewire_sys::pw_main_loop_quit(mainloop_ptr);
                }
            }
        }
    });
    _shutdown_timer
        .update_timer(
            Some(Duration::from_millis(100)),
            Some(Duration::from_millis(100)),
        )
        .into_result()
        .expect("Failed to arm shutdown timer");

    // RPC command timer: poll the mpsc channel every 50ms and process
    // commands from the RPC thread. 50ms worst-case latency is well
    // under human perception threshold for mode transitions.
    // Safety: core_ptr is the raw pointer to the PW core. The Core object
    // is owned by run_pipewire() and lives until after mainloop.run() returns.
    // The timer callback runs on the same PW main loop thread. The pointer
    // is stable for the duration of the main loop.
    let core_ptr = core.as_raw_ptr();
    let _rpc_timer = mainloop.loop_().add_timer({
        let graph = graph.clone();
        let routing_table = routing_table.clone();
        let current_mode = current_mode.clone();
        let event_tx = event_tx.clone();
        let link_proxies = link_proxies.clone();
        let component_registry = component_registry.clone();
        let reg_handle = reg_handle.clone();
        let watchdog_state = watchdog_state.clone();
        let gain_integrity_state = gain_integrity_state.clone();
        let graph_info_cache = graph_info_cache.clone();
        let active_venue = active_venue.clone();
        let gate_open = gate_open.clone();
        let pending_gains = pending_gains.clone();
        let reconcile_epoch = reconcile_epoch.clone();
        let settled_epoch = settled_epoch.clone();
        let pending_waiters = pending_waiters.clone();
        let limiter_record = limiter_record.clone();
        let coeffs = coeffs.clone();
        let gate_zero = gate_zero.clone();
        let limiter_check = limiter_check.clone();
        let close_reason = close_reason.clone();
        let pending_open = pending_open.clone();
        let limiter_gen = limiter_gen.clone();
        let last_writes = last_writes.clone();
        move |_expirations| {
            // Drain all pending commands.
            while let Ok(cmd) = cmd_rx.try_recv() {
                // Safety: core_ptr is valid for the duration of the main loop.
                // CoreRef is the borrowed form of Core — we reconstruct it from
                // the raw pointer to pass into dispatch_rpc_command.
                let core_ref = unsafe {
                    &*(core_ptr as *const pipewire::core::CoreRef)
                };
                dispatch_rpc_command(
                    cmd,
                    &graph,
                    &routing_table,
                    &current_mode,
                    &event_tx,
                    &link_proxies,
                    core_ref,
                    &reg_handle,
                    &component_registry,
                    &watchdog_state,
                    &gain_integrity_state,
                    &graph_info_cache,
                    &active_venue,
                    &gate_open,
                    &pending_gains,
                    &resolved_state_dir,
                    &resolved_venues_dir,
                    &reconcile_epoch,
                    &settled_epoch,
                    &pending_waiters,
                    &limiter_record,
                    &coeffs,
                    &gate_zero,
                    &limiter_check,
                    &close_reason,
                    &pending_open,
                    &limiter_gen,
                    &last_writes,
                );
            }
            // F-348 (e)+(f): a pending open_gate's read-back.
            poll_pending_open(&pending_open, &reg_handle, &gate_open, &close_reason,
                              &active_venue, &event_tx, &limiter_check, &limiter_gen, &last_writes);
        }
    });
    _rpc_timer
        .update_timer(
            Some(Duration::from_millis(50)),
            Some(Duration::from_millis(50)),
        )
        .into_result()
        .expect("Failed to arm RPC command timer");
    info!("RPC command timer armed (50ms polling)");

    // US-140: Settlement check timer — checks pending await_settled waiters.
    // Runs every 10ms to provide responsive settlement notification.
    // Settlement typically takes 2-42ms (1-2 PW main loop cycles).
    let _settlement_timer = mainloop.loop_().add_timer({
        let reconcile_epoch = reconcile_epoch.clone();
        let settled_epoch = settled_epoch.clone();
        let pending_waiters = pending_waiters.clone();
        let graph = graph.clone();
        let routing_table = routing_table.clone();
        let current_mode = current_mode.clone();
        move |_expirations| {
            check_pending_waiters(
                &pending_waiters,
                &reconcile_epoch,
                &settled_epoch,
                &graph,
                &routing_table,
                &current_mode,
            );
        }
    });
    _settlement_timer
        .update_timer(
            Some(Duration::from_millis(10)),
            Some(Duration::from_millis(10)),
        )
        .into_result()
        .expect("Failed to arm settlement timer");
    info!("Settlement check timer armed (10ms polling)");

    // Gain integrity timer: every 30s, run `pw-dump` and check that all
    // gain node Mult values are <= 1.0 (T-044-5). If any Mult > 1.0,
    // trigger watchdog safety mute.
    let _gain_timer = mainloop.loop_().add_timer({
        let gain_integrity_state = gain_integrity_state.clone();
        let watchdog_state = watchdog_state.clone();
        let reg_handle = reg_handle.clone();
        let event_tx = event_tx.clone();
        let graph = graph.clone();
        let gate_open = gate_open.clone();
        let gate_zero = gate_zero.clone();
        let limiter_record = limiter_record.clone();
        let coeffs = coeffs.clone();
        let limiter_check = limiter_check.clone();
        let close_reason = close_reason.clone();
        let limiter_gen = limiter_gen.clone();
        let last_writes = last_writes.clone();
        move |_expirations| {
            run_gain_integrity_check(
                &gain_integrity_state,
                &watchdog_state,
                &reg_handle,
                &event_tx,
                &graph,
                &gate_open,
                &gate_zero,
                (&limiter_record, &coeffs, &limiter_check, &limiter_gen, &last_writes),
                &close_reason,
            );
        }
    });
    _gain_timer
        .update_timer(
            Some(Duration::from_secs(30)),
            Some(Duration::from_secs(30)),
        )
        .into_result()
        .expect("Failed to arm gain integrity timer");
    info!("Gain integrity timer armed (30s polling)");

    // F-320 E: gate-zero timer. Until the gate state is confirmed (at GM
    // start, or after a closed-gate gain was found) it zeroes Mult and Add
    // on all 8 gains once the convolver is seen, and reads them back on the
    // next tick. Idle once confirmed.
    let _gate_zero_timer = mainloop.loop_().add_timer({
        let graph = graph.clone();
        let reg_handle = reg_handle.clone();
        let gate_zero = gate_zero.clone();
        move |_expirations| {
            run_gate_zero_tick(&gate_zero, &graph, &reg_handle);
        }
    });
    _gate_zero_timer
        .update_timer(
            Some(Duration::from_millis(GATE_ZERO_TICK_MS)),
            Some(Duration::from_millis(GATE_ZERO_TICK_MS)),
        )
        .into_result()
        .expect("Failed to arm gate-zero timer");
    info!("F-320 E: gate state unknown until all 8 gains read back at 0");

    // Graph info from PipeWire EVENTS (F-549 R2, team-lead; Architect check):
    // bind the "settings" metadata and fill the cache from its property
    // events (the initial burst at bind gives quantum/force-quantum/rate at
    // start-up, then every change). No timer, no pw-metadata/pw-dump. A second
    // registry proxy keeps this independent of the graph listener.
    let settings_registry = Rc::new(core.get_registry().expect("Failed to get PipeWire registry"));
    let settings_metadata: Rc<RefCell<Option<(pipewire::metadata::Metadata, pipewire::metadata::MetadataListener)>>> =
        Rc::new(RefCell::new(None));
    let _settings_registry_listener = settings_registry
        .add_listener_local()
        .global({
            let registry_weak = Rc::downgrade(&settings_registry);
            let settings_metadata = settings_metadata.clone();
            let graph_info_cache = graph_info_cache.clone();
            move |global| {
                if global.type_ != pipewire::types::ObjectType::Metadata {
                    return;
                }
                let is_settings = global
                    .props
                    .and_then(|p| p.get("metadata.name"))
                    .map(|n| n == "settings")
                    .unwrap_or(false);
                if !is_settings || settings_metadata.borrow().is_some() {
                    return;
                }
                let Some(registry) = registry_weak.upgrade() else { return };
                match registry.bind::<pipewire::metadata::Metadata, _>(global) {
                    Ok(metadata) => {
                        let cache = graph_info_cache.clone();
                        let listener = metadata
                            .add_listener_local()
                            .property(move |subject, key, _type, value| {
                                cache.borrow_mut().apply_settings_property(subject, key, value);
                                0
                            })
                            .register();
                        info!("F-549: graph info from the settings metadata events (id {})", global.id);
                        *settings_metadata.borrow_mut() = Some((metadata, listener));
                    }
                    Err(e) => log::warn!("F-549: binding the settings metadata failed: {}", e),
                }
            }
        })
        .register();

    info!("PipeWire main loop starting");
    mainloop.run();
    info!("PipeWire main loop exited");

    // Drop PipeWire objects in reverse order BEFORE calling deinit().
    drop(settings_metadata);
    drop(_settings_registry_listener);
    drop(settings_registry);
    drop(_settlement_timer);
    drop(_gate_zero_timer);
    drop(_gain_timer);
    drop(_rpc_timer);
    drop(_shutdown_timer);
    drop(_registry_listener);
    drop(_registry);
    drop(link_proxies);
    drop(graph);
    drop(core);
    drop(context);
    drop(mainloop);

    unsafe {
        pipewire::deinit();
    }
}

/// Dispatch a single RPC command on the PW main loop thread.
///
/// This runs inside the 50ms timer callback. It has full access to
/// the PW graph state (Rc<RefCell<>>) because it is on the PW thread.
#[cfg(feature = "pipewire-backend")]
fn dispatch_rpc_command(
    cmd: rpc::RpcCommand,
    graph: &std::rc::Rc<std::cell::RefCell<graph::GraphState>>,
    routing_table: &std::rc::Rc<routing::RoutingTable>,
    current_mode: &std::rc::Rc<std::cell::RefCell<Mode>>,
    event_tx: &std::sync::mpsc::Sender<rpc::GraphEvent>,
    link_proxies: &std::rc::Rc<std::cell::RefCell<std::collections::HashMap<(u32, u32), pipewire::link::Link>>>,
    core_ref: &pipewire::core::CoreRef,
    reg_handle: &registry::RegistryHandle,
    component_registry: &std::rc::Rc<std::cell::RefCell<lifecycle::ComponentRegistry>>,
    watchdog_state: &std::rc::Rc<std::cell::RefCell<watchdog::Watchdog>>,
    gain_integrity_state: &std::rc::Rc<std::cell::RefCell<gain_integrity::GainIntegrityCheck>>,
    graph_info_cache: &std::rc::Rc<std::cell::RefCell<rpc::GraphInfoSnapshot>>,
    active_venue: &std::rc::Rc<std::cell::RefCell<Option<String>>>,
    gate_open: &std::rc::Rc<std::cell::RefCell<bool>>,
    pending_gains: &std::rc::Rc<std::cell::RefCell<Vec<(String, f64)>>>,
    resolved_state_dir: &std::path::Path,
    resolved_venues_dir: &std::path::Path,
    reconcile_epoch: &std::rc::Rc<std::cell::Cell<u64>>,
    settled_epoch: &std::rc::Rc<std::cell::Cell<u64>>,
    pending_waiters: &std::rc::Rc<std::cell::RefCell<Vec<rpc::PendingSettlementWaiter>>>,
    limiter_record: &Option<Result<limiter_guard::LimiterRecord, String>>,
    coeffs: &Option<(std::path::PathBuf, std::path::PathBuf)>,
    gate_zero: &std::rc::Rc<std::cell::RefCell<gate_zero::GateZero>>,
    limiter_check: &std::rc::Rc<std::cell::RefCell<Option<Result<(), String>>>>,
    close_reason: &std::rc::Rc<std::cell::RefCell<Option<gate_zero::CloseReason>>>,
    pending_open: &std::rc::Rc<std::cell::RefCell<Option<PendingOpen>>>,
    limiter_gen: &std::rc::Rc<std::cell::RefCell<Option<open_guard::Generation>>>,
    last_writes: &std::rc::Rc<std::cell::RefCell<Option<(u32, Vec<open_guard::Write>)>>>,
) {
    use rpc::{DeviceStatus, GraphEvent, LinkSnapshot, RpcResult};

    match cmd {
        rpc::RpcCommand::SetMode { mode, reply } => {
            let old_mode = *current_mode.borrow();
            if mode == old_mode {
                // No-op: already in the requested mode.
                // US-140: Return current epoch even on no-op.
                let _ = reply.send(RpcResult::OkWithEpoch {
                    epoch: reconcile_epoch.get(),
                });
                return;
            }

            // 1. Update mode.
            *current_mode.borrow_mut() = mode;
            info!("Mode transition: {} -> {}", old_mode, mode);

            // 1b. Set quantum for the new mode (F-230, F-249).
            // force-quantum=256 in every mode (1c q256, Arch plan r2 §3).
            // F-549 R2: the graph-info poll runs only every 30 s, so record
            // the quantum GM just set instead of waiting for the next poll.
            if let Some(q) = set_quantum_for_mode(mode) {
                graph_info_cache.borrow_mut().record_force_quantum(q);
            }

            // 2. Run reconciliation.
            let g = graph.borrow();
            let result = reconcile::reconcile(&g, routing_table, mode);

            // Log any missing endpoints (mode transition — log all, no dedup).
            for endpoint in &result.missing_endpoints {
                log::warn!("Required link endpoint missing (will retry): {}", endpoint);
            }

            // US-140: Update epoch counters after reconcile, before applying link actions.
            if result.actions.is_empty() {
                settled_epoch.set(reconcile_epoch.get());
            } else {
                reconcile_epoch.set(reconcile_epoch.get() + 1);
            }

            // 3. Apply link actions.
            registry::apply_actions(
                &result.actions,
                core_ref,
                reg_handle,
                &g,
                event_tx,
                link_proxies,
            );

            // 3b. D-063: Close the gate on standby transition.
            // Standby means "no audio" — gains must be zeroed.
            if mode == Mode::Standby && *gate_open.borrow() {
                if let Some(convolver) = g.node_by_name(watchdog::CONVOLVER_NODE_NAME) {
                    zero_every_gain(reg_handle, convolver.id);
                }
                *gate_open.borrow_mut() = false;
                info!("D-063: Gate closed on standby transition");
                let _ = event_tx.send(GraphEvent::GateClosed {
                    reason: "standby transition".to_string(),
                });
            }
            drop(g);

            // 4. Send reply with epoch (US-140 AC #3).
            let _ = reply.send(RpcResult::OkWithEpoch {
                epoch: reconcile_epoch.get(),
            });

            // 5. Emit mode_changed event.
            let _ = event_tx.send(GraphEvent::ModeChanged {
                from: old_mode.to_string(),
                to: mode.to_string(),
            });
        }

        rpc::RpcCommand::GetState { reply } => {
            let g = graph.borrow();
            let mode = *current_mode.borrow();
            let reg = component_registry.borrow();
            let gi_cache = graph_info_cache.borrow();
            let is_gate_open = *gate_open.borrow();
            let venue = active_venue.borrow().clone();
            let mut snap = build_state_snapshot(&g, mode, &reg);
            // US-123 AC #7: populate boot state fields.
            snap.gate_open = is_gate_open;
            snap.gate_state = gate_state_str(&gate_zero.borrow(), is_gate_open).to_string();
            snap.limiter = match (&*limiter_gen.borrow(), limiter_record) {
                // F-348: the indicators follow the loaded generation's limits.
                (Some(g), Some(Ok(_))) => limiter_guard::status_json(&Some(Ok(g.record.clone())), &limiter_check.borrow()),
                _ => limiter_guard::status_json(limiter_record, &limiter_check.borrow()),
            };
            if let Some(r) = close_reason.borrow().as_ref() {
                snap.close_reason = Some(r.text.clone());
                snap.close_reason_code = Some(r.code.to_string());
                snap.close_reason_channels = r.channels.clone();
                snap.close_reason_at_ms = Some(r.at_ms);
            }
            snap.venue_loaded = venue.is_some();
            snap.persisted_venue = venue;
            snap.quantum = if gi_cache.force_quantum > 0 {
                gi_cache.force_quantum
            } else {
                gi_cache.quantum
            };
            let _ = reply.send(snap);
        }

        rpc::RpcCommand::GetDevices { reply } => {
            let reg = component_registry.borrow();
            let devices = reg
                .all_health()
                .into_iter()
                .map(|(name, health)| DeviceStatus {
                    name: name.to_string(),
                    node_name: name.to_string(),
                    status: health.as_str().to_string(),
                })
                .collect();
            let _ = reply.send(devices);
        }

        rpc::RpcCommand::GetLinks { reply } => {
            let g = graph.borrow();
            let mode = *current_mode.borrow();
            let desired = routing_table.links_for(mode);
            // US-140 AC #8: Fix missing calculation — use reconciler to check
            // each desired link against actual graph by port pair, not total
            // link count (which includes links GM didn't create).
            let missing = count_missing_links(&g, routing_table, mode);
            let actual = desired.len() - missing;
            let snap = LinkSnapshot {
                mode: mode.to_string(),
                desired: desired.len(),
                actual,
                missing,
                links: Vec::new(), // Detailed link info comes with GM-3 integration.
            };
            let _ = reply.send(snap);
        }

        rpc::RpcCommand::WatchdogStatus { reply } => {
            let wd = watchdog_state.borrow();
            let _ = reply.send(wd.status());
        }

        rpc::RpcCommand::WatchdogUnlatch { reply } => {
            // F-320 D: unlatch writes no Mult and leaves the gate closed.
            let result = watchdog::handle_unlatch(&mut watchdog_state.borrow_mut());
            match result {
                Ok(()) => {
                    let _ = event_tx.send(GraphEvent::WatchdogUnlatched);
                    let _ = reply.send(RpcResult::Ok);
                }
                Err(e) => {
                    let _ = reply.send(RpcResult::Error(e));
                }
            }
        }

        rpc::RpcCommand::GainIntegrityStatus { reply } => {
            let gi = gain_integrity_state.borrow();
            let _ = reply.send(gi.status());
        }

        rpc::RpcCommand::GetGraphInfo { reply } => {
            let mut snap = graph_info_cache.borrow().clone();
            // F-549 R2: the driver node from GM's own graph (no pw-dump).
            snap.driver_node = graph
                .borrow()
                .nodes()
                .find(|n| n.name.starts_with(USBSTREAMER_DRIVER_PREFIX))
                .map(|n| n.name.clone())
                .unwrap_or_default();
            let _ = reply.send(snap);
        }

        rpc::RpcCommand::ListVenues { reply } => {
            let venues = venue::list_venues(&resolved_venues_dir);
            let _ = reply.send(venues);
        }

        rpc::RpcCommand::GetVenue { reply } => {
            let name = active_venue.borrow().clone();
            let _ = reply.send(name);
        }

        rpc::RpcCommand::SetVenue { name, reply } => {
            use rpc::RpcResult;

            // 1. Load and validate the venue profile.
            let profile = match venue::find_venue(&resolved_venues_dir, &name) {
                Ok(p) => p,
                Err(e) => {
                    let _ = reply.send(RpcResult::Error(e));
                    return;
                }
            };

            // 2. Compute linear gain values and store as pending (D-063).
            let gains = venue::venue_gains(&profile);
            *pending_gains.borrow_mut() = gains.clone();
            *active_venue.borrow_mut() = Some(name.clone());

            // US-123 AC #4: Persist venue name to disk for crash recovery.
            venue::persist_venue_name(&name, &resolved_state_dir);

            // 3. If gate is open, apply gains immediately (hot venue switch).
            // NOTE: Gains are applied in a single loop iteration with no ramp.
            // This may cause an audible click if gain values change significantly.
            // Acceptable for venue switch (operator action, not mid-performance).
            if *gate_open.borrow() {
                let g = graph.borrow();
                if let Some(convolver) = g.node_by_name(watchdog::CONVOLVER_NODE_NAME) {
                    let mut applied = 0usize;
                    // D-124: never a venue gain on a silent slot.
                    let silent = last_writes.borrow().as_ref()
                        .map(|(_, w)| open_guard::silent_gains(w)).unwrap_or_default();
                    for (param_name, mult) in gains.iter().filter(|(n, _)| !silent.contains(n)) {
                        let prefixed = format!("{}:Mult", param_name);
                        if reg_handle.set_node_param_mult(convolver.id, &prefixed, *mult as f32) {
                            info!("set_venue (hot): {} = {:.6}", prefixed, mult);
                            applied += 1;
                        }
                    }
                    info!("set_venue: '{}' hot-applied ({}/{} gains)", name, applied, gains.len());
                }
            } else {
                info!("set_venue: '{}' loaded ({} gains pending, gate closed)", name, gains.len());
            }

            let _ = reply.send(RpcResult::Ok);
        }

        rpc::RpcCommand::OpenGate { reply } => {
            // F-320 E c1/c2: refused while the gate state is unknown (the
            // gains not yet read back at 0), before any Mult write.
            if !gate_zero.borrow().confirmed() {
                let e = GATE_UNKNOWN_REFUSAL.to_string();
                log::warn!("open_gate refused: {}", e);
                let _ = reply.send(RpcResult::Error(e));
                return;
            }

            // F-320 D: refused while the watchdog is latched, before any
            // other check and before any Mult write.
            if let Err(e) = watchdog::open_gate_allowed(&watchdog_state.borrow()) {
                log::warn!("open_gate refused: {}", e);
                let _ = reply.send(RpcResult::Error(e));
                return;
            }

            let gains = pending_gains.borrow().clone();
            if let Err(e) = venue::open_gate_precheck(&gains, *gate_open.borrow()) {
                let _ = reply.send(RpcResult::Error(e));
                return;
            }

            if pending_open.borrow().is_some() {
                let _ = reply.send(RpcResult::Error("open_gate already in progress".to_string()));
                return;
            }

            let g = graph.borrow();
            // F-348 (a): one filter chain only.
            let count = |name: &str| g.nodes().filter(|n| n.name == name).count();
            let chains = open_guard::check_one_chain(count(open_guard::CONVOLVER), count(open_guard::CONVOLVER_OUT));
            let convolver_id = g.node_by_name(watchdog::CONVOLVER_NODE_NAME).map(|c| c.id);
            drop(g);
            if let Err(e) = chains {
                log::warn!("open_gate refused: {}", e);
                *limiter_check.borrow_mut() = Some(Err(e.clone()));
                let _ = reply.send(RpcResult::Error(e));
                return;
            }
            let convolver_id = match convolver_id {
                Some(id) => id,
                None => {
                    let _ = reply.send(RpcResult::Error("convolver node not found in graph".to_string()));
                    return;
                }
            };

            // F-348 (b) the guard, (c) the cap, (d) the plan; fail closed.
            let plan = match run_pw_dump(PW_DUMP_TIMEOUT_OPEN_GATE)
                .and_then(|j| limiter_verdict(limiter_record, coeffs, &j, Some(!*gate_open.borrow())))
            {
                Ok(p) => p,
                Err(e) => {
                    log::warn!("open_gate refused: {}", e);
                    *limiter_check.borrow_mut() = Some(Err(e.clone()));
                    let _ = reply.send(RpcResult::Error(e));
                    return;
                }
            };
            match plan {
                // No coefficient store / no record (dev builds): the gains at once.
                None => {
                    if limiter_record.is_some() {
                        *limiter_check.borrow_mut() = Some(Ok(()));
                    }
                    write_gains_and_open(reg_handle, convolver_id, &gains, gate_open, close_reason, active_venue, event_tx);
                    let _ = reply.send(RpcResult::Ok);
                }
                // (d) write th, clamps, delays with the gate closed; (e)+(f)
                // in poll_pending_open once the writes are applied.
                Some(plan) => {
                    for w in &plan.writes {
                        reg_handle.set_node_param_mult(convolver_id, &w.key, w.value as f32);
                    }
                    info!("F-348: {} wrote {} limiter/clamp/delay values; reading back", plan.gen.name, plan.writes.len());
                    let now = std::time::Instant::now();
                    *pending_open.borrow_mut() = Some(PendingOpen {
                        reply,
                        plan,
                        gains,
                        convolver_id,
                        deadline: now + OPEN_READBACK_DEADLINE,
                        next_read: now + OPEN_READBACK_EVERY,
                    });
                }
            }
        }

        rpc::RpcCommand::CloseGate { reply } => {
            if let Some(p) = pending_open.borrow_mut().take() {
                let _ = p.reply.send(RpcResult::Error("open_gate cancelled by close_gate".to_string()));
            }
            let g = graph.borrow();
            let convolver_id = g.node_by_name(watchdog::CONVOLVER_NODE_NAME).map(|c| c.id);
            drop(g);
            if let Some(id) = convolver_id {
                // add-2: every discovered gain_*, like the web UI's mute_all.
                zero_every_gain(reg_handle, id);
            }

            *gate_open.borrow_mut() = false;
            info!("D-063: Gate closed (all gains zeroed)");

            let _ = event_tx.send(GraphEvent::GateClosed {
                reason: "close_gate RPC".to_string(),
            });
            let _ = reply.send(RpcResult::Ok);
        }

        rpc::RpcCommand::GetGate { reply } => {
            let is_gate_open = *gate_open.borrow();
            let _ = reply.send(rpc::GateStatus {
                gate_open: is_gate_open,
                gate_state: gate_state_str(&gate_zero.borrow(), is_gate_open).to_string(),
                has_pending_gains: !pending_gains.borrow().is_empty(),
                venue: active_venue.borrow().clone(),
            });
        }

        rpc::RpcCommand::AwaitSettled { since_epoch, timeout_ms, reply } => {
            // US-140: Check if already settled. If so, reply immediately.
            if settled_epoch.get() >= since_epoch {
                let g = graph.borrow();
                let mode = *current_mode.borrow();
                let desired = routing_table.links_for(mode);
                let missing = count_missing_links(&g, routing_table, mode);
                let actual = desired.len() - missing;
                let _ = reply.send(rpc::SettlementResult {
                    ok: true,
                    settled_epoch: settled_epoch.get(),
                    desired: desired.len(),
                    actual,
                    missing,
                    reason: None,
                });
            } else {
                // Not yet settled — add to pending waiters.
                let deadline = std::time::Instant::now()
                    + std::time::Duration::from_millis(timeout_ms);
                pending_waiters.borrow_mut().push(rpc::PendingSettlementWaiter {
                    since_epoch,
                    deadline,
                    reply,
                });
            }
        }
    }
}

/// US-140: Count missing desired links by running reconciliation and
/// counting Create actions. This gives the accurate "missing" count
/// because the reconciler resolves node matchers and port names to
/// actual port IDs, then checks which desired links exist in the graph.
///
/// Replaces the broken `desired.len() - g.link_count()` calculation
/// that compared against TOTAL graph links (AC #8).
#[cfg(feature = "pipewire-backend")]
fn count_missing_links(
    graph: &graph::GraphState,
    routing_table: &routing::RoutingTable,
    mode: routing::Mode,
) -> usize {
    let result = reconcile::reconcile(graph, routing_table, mode);
    result.actions.iter().filter(|a| matches!(a, reconcile::LinkAction::Create { .. })).count()
}

/// US-140: Check pending settlement waiters and send replies for those that
/// have settled or timed out.
///
/// Called every 10ms on the PW main loop thread. Drains waiters that are
/// satisfied or expired.
#[cfg(feature = "pipewire-backend")]
fn check_pending_waiters(
    pending_waiters: &std::rc::Rc<std::cell::RefCell<Vec<rpc::PendingSettlementWaiter>>>,
    reconcile_epoch: &std::rc::Rc<std::cell::Cell<u64>>,
    settled_epoch: &std::rc::Rc<std::cell::Cell<u64>>,
    graph: &std::rc::Rc<std::cell::RefCell<graph::GraphState>>,
    routing_table: &std::rc::Rc<routing::RoutingTable>,
    current_mode: &std::rc::Rc<std::cell::RefCell<routing::Mode>>,
) {
    let mut waiters = pending_waiters.borrow_mut();
    if waiters.is_empty() {
        return;
    }

    let now = std::time::Instant::now();
    let current_settled = settled_epoch.get();
    let g = graph.borrow();
    let mode = *current_mode.borrow();
    let desired = routing_table.links_for(mode);
    let missing = count_missing_links(&g, routing_table, mode);
    let actual = desired.len() - missing;

    // Process waiters: remove those that are settled or timed out.
    waiters.retain(|waiter| {
        if current_settled >= waiter.since_epoch {
            // Settled — send success reply.
            let _ = waiter.reply.send(rpc::SettlementResult {
                ok: true,
                settled_epoch: current_settled,
                desired: desired.len(),
                actual,
                missing,
                reason: None,
            });
            false // remove from list
        } else if now >= waiter.deadline {
            // Timeout — send error reply.
            let _ = waiter.reply.send(rpc::SettlementResult {
                ok: false,
                settled_epoch: current_settled,
                desired: desired.len(),
                actual,
                missing,
                reason: Some("timeout".to_string()),
            });
            false // remove from list
        } else {
            true // keep waiting
        }
    });
}

/// One `pw-dump` snapshot as text: the ONLY pw-dump spawn in GM. Used by the
/// 30-s gain-integrity check and, on demand, by the limiter gate guard on
/// open_gate (no graph-info polling, F-549 R2). F-590: bounded by `timeout`
/// (the child is killed at the deadline), so a wedged pw-dump can never
/// freeze the main loop; callers fail closed on the error.
#[cfg(feature = "pipewire-backend")]
fn run_pw_dump(timeout: std::time::Duration) -> Result<String, String> {
    let out = subproc::output_with_timeout("pw-dump", &["--no-colors"], timeout)?;
    String::from_utf8(out).map_err(|_| "pw-dump output not UTF-8".to_string())
}

/// F-590: the open_gate guard's read (the operator waits on it) and the
/// 30-s gain check's read.
#[cfg(feature = "pipewire-backend")]
const PW_DUMP_TIMEOUT_OPEN_GATE: std::time::Duration = std::time::Duration::from_secs(2);
#[cfg(feature = "pipewire-backend")]
const PW_DUMP_TIMEOUT_GAIN_CHECK: std::time::Duration = std::time::Duration::from_secs(5);

/// F-348 (AE N1): a GM without the limiter record or the coefficient store
/// refuses open_gate (an Err record) unless `no_limiter_guard` (dev stacks).
fn guard_config(
    record: Option<Result<limiter_guard::LimiterRecord, String>>,
    have_coeffs: bool,
    no_limiter_guard: bool,
) -> Option<Result<limiter_guard::LimiterRecord, String>> {
    if no_limiter_guard {
        if record.is_none() || !have_coeffs {
            log::warn!("--no-limiter-guard: open_gate without the full limiter guard (DEV ONLY)");
        }
        return record;
    }
    let missing = match (&record, have_coeffs) {
        (None, _) => Some("no --limiter-record"),
        (Some(_), false) => Some("no --coeffs-dir/--coeffs-loaded"),
        _ => None,
    };
    match missing {
        Some(m) => {
            let e = format!("{}: the limiter guard is not configured, open_gate refused \
                             (--no-limiter-guard is for dev stacks only)", m);
            log::error!("{}", e);
            Some(Err(e))
        }
        None => record,
    }
}

/// The limiter guard on one pw-dump (limiter r4 §4 + F-581 G1/G2): Ok when
/// GM has no record (no guard configured). The first problem otherwise.
#[cfg(feature = "pipewire-backend")]
fn limiter_verdict(
    limiter_record: &Option<Result<limiter_guard::LimiterRecord, String>>,
    coeffs: &Option<(std::path::PathBuf, std::path::PathBuf)>,
    pw_dump_json: &str,
    // F-628: Some(gate_closed) on the open_gate path, where the marker may
    // move; None on the periodic check, which never moves it.
    adopt: Option<bool>,
) -> Result<Option<OpenPlan>, String> {
    let shipped = match limiter_record {
        None => return Ok(None),
        Some(r) => r.as_ref().map_err(|e| format!("limiter record unreadable: {}", e))?,
    };
    let params: std::collections::BTreeMap<String, f64> =
        limiter_guard::parse_pw_dump_params(pw_dump_json)?.into_iter().collect();
    // F-348 (b): the shipped record's pinned settings; th is checked at (e).
    open_guard::check_pinned(shipped, &params)?;
    let (dir, marker) = match coeffs {
        Some(c) => c,
        None => return Ok(None),
    };
    // F-628: a new generation with the same audio in all 5 filter files is
    // adopted without a PipeWire restart (gate closed only); otherwise G1
    // below refuses as before ("filters changed, restart needed").
    let gen = match adopt {
        Some(gate_closed) => {
            match open_guard::adopt_same_audio(dir, marker, gate_closed) {
                Ok(Some((from, to))) => info!(
                    "F-628: {} -> {}, the same audio in all 5 filter files; no restart needed", from, to),
                Ok(None) => {}
                Err(why) => info!("F-628: no restart-skip ({})", why),
            }
            // (b) G1 + G2 + the f_max rule, (c) the cap, (d) the writes.
            open_guard::load_generation(dir, marker, shipped)?
        }
        // The periodic check (Arch, F-628): READ-ONLY. A same-audio
        // `current` is checked as the generation the next Open Gate will
        // adopt (no "restart needed": none is); the marker is not touched.
        None => match open_guard::pending_same_audio(dir, marker) {
            Some((loaded, current)) => {
                log_pending_once(&loaded, &current);
                open_guard::load_generation_as(dir, current, shipped)?
            }
            None => open_guard::load_generation(dir, marker, shipped)?,
        },
    };
    open_guard::check_f_max(&dir.join(&gen.name), &gen)?;
    let writes = open_guard::plan_writes(shipped, &gen, &params)?;
    Ok(Some(OpenPlan { gen, writes }))
}

/// F-628: log "no restart needed" once per (loaded, current) pair, not on
/// every 30-s check.
#[cfg(feature = "pipewire-backend")]
fn log_pending_once(loaded: &str, current: &str) {
    static LAST: std::sync::Mutex<Option<(String, String)>> = std::sync::Mutex::new(None);
    let key = (loaded.to_string(), current.to_string());
    let mut last = LAST.lock().unwrap_or_else(|e| e.into_inner());
    if last.as_ref() != Some(&key) {
        info!("F-628: no restart needed: {} -> {} holds the same audio; the new settings \
               apply at the next Open Gate", loaded, current);
        *last = Some(key);
    }
}

/// F-348: what open_gate writes and then reads back before the gains.
#[cfg(feature = "pipewire-backend")]
#[derive(Debug, Clone)]
struct OpenPlan {
    gen: open_guard::Generation,
    writes: Vec<open_guard::Write>,
}

/// F-348 (e): an open_gate waiting for its read-back (one PW loop turn at
/// least, so the writes are applied; the RPC reply is sent from the RPC
/// timer when the read-back is done).
#[cfg(feature = "pipewire-backend")]
struct PendingOpen {
    reply: std::sync::mpsc::Sender<rpc::RpcResult>,
    plan: OpenPlan,
    gains: Vec<(String, f64)>,
    convolver_id: u32,
    deadline: std::time::Instant,
    next_read: std::time::Instant,
}

#[cfg(feature = "pipewire-backend")]
const OPEN_READBACK_DEADLINE: std::time::Duration = std::time::Duration::from_secs(3);
#[cfg(feature = "pipewire-backend")]
const OPEN_READBACK_EVERY: std::time::Duration = std::time::Duration::from_millis(200);

/// D-063 gains for the 8 known channels + the gate state + the event.
#[cfg(feature = "pipewire-backend")]
fn write_gains_and_open(
    reg_handle: &registry::RegistryHandle,
    convolver_id: u32,
    gains: &[(String, f64)],
    gate_open: &std::rc::Rc<std::cell::RefCell<bool>>,
    close_reason: &std::rc::Rc<std::cell::RefCell<Option<gate_zero::CloseReason>>>,
    active_venue: &std::rc::Rc<std::cell::RefCell<Option<String>>>,
    event_tx: &std::sync::mpsc::Sender<rpc::GraphEvent>,
) {
    // D-063: Cosine ramp-up over 30 steps, applied within one PW loop
    // iteration (PipeWire coalesces them: effectively a step to the target).
    let steps = 30u32;
    for step in 1..=steps {
        let t = std::f64::consts::PI * step as f64 / steps as f64;
        let ramp = (1.0 - t.cos()) / 2.0;
        for (param_name, target_mult) in gains {
            let prefixed = format!("{}:Mult", param_name);
            reg_handle.set_node_param_mult(convolver_id, &prefixed, (*target_mult * ramp) as f32);
        }
    }
    *gate_open.borrow_mut() = true;
    *close_reason.borrow_mut() = None;
    let venue_name = active_venue.borrow().clone().unwrap_or_default();
    info!("D-063: Gate opened for '{}' ({} channels, {} ramp steps)", venue_name, gains.len(), steps);
    let _ = event_tx.send(rpc::GraphEvent::GateOpened { venue: venue_name, channels: gains.len() });
}

/// F-348 (e)+(f): read the open_gate writes back; on success the venue gains.
#[cfg(feature = "pipewire-backend")]
#[allow(clippy::too_many_arguments)]
fn poll_pending_open(
    pending: &std::rc::Rc<std::cell::RefCell<Option<PendingOpen>>>,
    reg_handle: &registry::RegistryHandle,
    gate_open: &std::rc::Rc<std::cell::RefCell<bool>>,
    close_reason: &std::rc::Rc<std::cell::RefCell<Option<gate_zero::CloseReason>>>,
    active_venue: &std::rc::Rc<std::cell::RefCell<Option<String>>>,
    event_tx: &std::sync::mpsc::Sender<rpc::GraphEvent>,
    limiter_check: &std::rc::Rc<std::cell::RefCell<Option<Result<(), String>>>>,
    limiter_gen: &std::rc::Rc<std::cell::RefCell<Option<open_guard::Generation>>>,
    last_writes: &std::rc::Rc<std::cell::RefCell<Option<(u32, Vec<open_guard::Write>)>>>,
) {
    let now = std::time::Instant::now();
    if pending.borrow().as_ref().map_or(true, |p| now < p.next_read) {
        return;
    }
    let verdict = {
        let p = pending.borrow();
        let p = p.as_ref().expect("checked above");
        run_pw_dump(PW_DUMP_TIMEOUT_OPEN_GATE)
            .and_then(|j| limiter_guard::parse_pw_dump_params(&j))
            .and_then(|v| open_guard::check_readback(&p.plan.writes, &v.into_iter().collect()))
    };
    let p = match verdict {
        Err(e) if now < pending.borrow().as_ref().expect("checked above").deadline => {
            log::debug!("F-348 read-back not yet: {}", e);
            pending.borrow_mut().as_mut().expect("checked above").next_read = now + OPEN_READBACK_EVERY;
            return;
        }
        Err(e) => {
            let p = pending.borrow_mut().take().expect("checked above");
            log::warn!("open_gate refused: {} (th/clamp/delay left as read back; gate closed)", e);
            *limiter_check.borrow_mut() = Some(Err(e.clone()));
            let _ = p.reply.send(rpc::RpcResult::Error(e));
            return;
        }
        Ok(()) => pending.borrow_mut().take().expect("checked above"),
    };
    info!("F-348: {} limiter/clamp/delay values of {} ({}) read back; opening",
          p.plan.writes.len(), p.plan.gen.name, p.plan.gen.source);
    *limiter_check.borrow_mut() = Some(Ok(()));
    *limiter_gen.borrow_mut() = Some(p.plan.gen.clone());
    *last_writes.borrow_mut() = Some((p.convolver_id, p.plan.writes.clone()));
    // D-124: a silent slot (no speaker / no power data) keeps gain 0.
    let silent = open_guard::silent_gains(&p.plan.writes);
    if !silent.is_empty() {
        info!("D-124: silent (no own speaker + amp data): {}", silent.join(", "));
    }
    let gains: Vec<(String, f64)> = p.gains.iter().filter(|(n, _)| !silent.contains(n)).cloned().collect();
    write_gains_and_open(reg_handle, p.convolver_id, &gains, gate_open, close_reason, active_venue, event_tx);
    let _ = p.reply.send(rpc::RpcResult::Ok);
}

/// F-320 E: the gate-zero tick period. The write and its read-back are one
/// tick apart, so the gate reads "closed" about 2 ticks after the convolver
/// appears.
#[cfg(feature = "pipewire-backend")]
const GATE_ZERO_TICK_MS: u64 = 1000;

/// F-320 E: open_gate's refusal while the gate state is unknown.
#[cfg(feature = "pipewire-backend")]
/// It starts with a stable code (`gate_state_unknown`) the web UI keys its
/// UX text on (UX r1 74edd8a7); the rest is the fallback text.
const GATE_UNKNOWN_REFUSAL: &str = "gate_state_unknown: GraphManager has not yet \
read all gains back at 0 (after its start or a closed-gate gain); try again in a few seconds";

/// "open", "closed" or "unknown" for get_state / get_gate (F-320 E).
#[cfg(feature = "pipewire-backend")]
fn gate_state_str(gate_zero: &gate_zero::GateZero, gate_open: bool) -> &'static str {
    if !gate_zero.confirmed() {
        "unknown"
    } else if gate_open {
        "open"
    } else {
        "closed"
    }
}

/// Mult 0 and Add 0 on each named gain builtin of the convolver node
/// `convolver_id`. False if a write failed.
#[cfg(feature = "pipewire-backend")]
fn write_gain_zeros(reg_handle: &registry::RegistryHandle, convolver_id: u32, names: &[String]) -> bool {
    let mut ok = true;
    for name in names {
        // set_node_param_mult sets any Float control by its prefixed name.
        ok &= reg_handle.set_node_param_mult(convolver_id, &format!("{}:Mult", name), 0.0);
        ok &= reg_handle.set_node_param_mult(convolver_id, &format!("{}:Add", name), 0.0);
    }
    ok
}

/// F-320 E: zero the named gains on the convolver in `g`. False when the
/// convolver is missing or a write failed.
#[cfg(feature = "pipewire-backend")]
fn zero_named_gains(reg_handle: &registry::RegistryHandle, g: &graph::GraphState, names: &[String]) -> bool {
    match g.node_by_name(watchdog::CONVOLVER_NODE_NAME) {
        Some(c) => write_gain_zeros(reg_handle, c.id, names),
        None => false,
    }
}

/// F-348 add-2 (9fad423c): every GM path that mutes (close_gate, standby,
/// the watchdog, a gain-integrity violation) zeroes EVERY gain_* stage, as
/// the web UI's mute_all does: the 8 known ones at once (the fast safety
/// path), then every other gain_* a pw-dump discovers on the convolver.
/// False if a write failed; a failed discovery read is logged (the 8 known
/// stages are zeroed regardless).
#[cfg(feature = "pipewire-backend")]
pub(crate) fn zero_every_gain(reg_handle: &registry::RegistryHandle, convolver_id: u32) -> bool {
    let known = gate_zero::mute_names(std::iter::empty());
    let mut ok = write_gain_zeros(reg_handle, convolver_id, &known);
    match run_pw_dump(PW_DUMP_TIMEOUT_OPEN_GATE).and_then(|j| gate_zero::parse_pw_dump_levels(&j)) {
        Ok(Some(levels)) => {
            let extra: Vec<String> = gate_zero::mute_names(levels.iter().map(|l| l.name.as_str()))
                .into_iter()
                .skip(known.len())
                .collect();
            if !extra.is_empty() {
                log::warn!("zeroing {} more gain stage(s): {}", extra.len(), extra.join(", "));
                ok &= write_gain_zeros(reg_handle, convolver_id, &extra);
            }
        }
        Ok(None) => log::warn!("zero_every_gain: {} not in the pw-dump", watchdog::CONVOLVER_NODE_NAME),
        Err(e) => log::warn!("zero_every_gain: discovery read failed: {} (the 8 known stages are zeroed)", e),
    }
    ok
}

/// The live graph for the gate-zero state machine.
#[cfg(feature = "pipewire-backend")]
struct LiveGains<'a> {
    graph: &'a graph::GraphState,
    reg_handle: &'a registry::RegistryHandle,
}

#[cfg(feature = "pipewire-backend")]
impl gate_zero::GainPort for LiveGains<'_> {
    fn convolver_present(&self) -> bool {
        self.graph.node_by_name(watchdog::CONVOLVER_NODE_NAME).is_some()
    }
    fn write_zeros(&mut self, names: &[String]) -> bool {
        zero_named_gains(self.reg_handle, self.graph, names)
    }
    fn read_levels(&mut self) -> Result<Option<Vec<gate_zero::GainLevel>>, String> {
        run_pw_dump(PW_DUMP_TIMEOUT_GAIN_CHECK).and_then(|j| gate_zero::parse_pw_dump_levels(&j))
    }
}

/// One gate-zero tick (F-320 E c1, and the read-back after a c2 finding).
#[cfg(feature = "pipewire-backend")]
fn run_gate_zero_tick(
    gate_zero: &std::rc::Rc<std::cell::RefCell<gate_zero::GateZero>>,
    graph: &std::rc::Rc<std::cell::RefCell<graph::GraphState>>,
    reg_handle: &registry::RegistryHandle,
) {
    if gate_zero.borrow().confirmed() {
        return;
    }
    let g = graph.borrow();
    let mut port = LiveGains { graph: &g, reg_handle };
    let mut z = gate_zero.borrow_mut();
    match z.tick(&mut port) {
        gate_zero::Tick::Idle => {}
        gate_zero::Tick::Wrote => {
            info!("F-320 E: Mult 0 + Add 0 written on all 8 gains (write {}); reading back", z.attempts());
        }
        gate_zero::Tick::Confirmed => {
            info!("F-320 E: all 8 gains read back at 0; gate state confirmed (closed)");
        }
        gate_zero::Tick::ReadbackFailed(e) => {
            log::warn!("F-320 E: gate state stays unknown: {}; writing 0 again", e);
        }
    }
}

/// Run one cycle of the gain integrity check (T-044-5).
///
/// Spawns `pw-dump` as a subprocess, parses gain node Mult values,
/// and checks that all are <= 1.0. If any Mult > 1.0, triggers the
/// watchdog's safety mute mechanism.
///
/// This runs on the PW main loop thread every 30s. The subprocess
/// overhead (~50ms) is acceptable for a control-plane check (AE approved).
#[cfg(feature = "pipewire-backend")]
fn run_gain_integrity_check(
    gain_integrity_state: &std::rc::Rc<std::cell::RefCell<gain_integrity::GainIntegrityCheck>>,
    _watchdog_state: &std::rc::Rc<std::cell::RefCell<watchdog::Watchdog>>,
    reg_handle: &registry::RegistryHandle,
    event_tx: &std::sync::mpsc::Sender<rpc::GraphEvent>,
    graph: &std::rc::Rc<std::cell::RefCell<graph::GraphState>>,
    gate_open: &std::rc::Rc<std::cell::RefCell<bool>>,
    gate_zero: &std::rc::Rc<std::cell::RefCell<gate_zero::GateZero>>,
    limiter: (
        &Option<Result<limiter_guard::LimiterRecord, String>>,
        &Option<(std::path::PathBuf, std::path::PathBuf)>,
        &std::rc::Rc<std::cell::RefCell<Option<Result<(), String>>>>,
        &std::rc::Rc<std::cell::RefCell<Option<open_guard::Generation>>>,
        &std::rc::Rc<std::cell::RefCell<Option<(u32, Vec<open_guard::Write>)>>>,
    ),
    close_reason: &std::rc::Rc<std::cell::RefCell<Option<gate_zero::CloseReason>>>,
) {
    // F-320 E c2: the gate state when the read starts.
    let closed_at_read_start = !*gate_open.borrow();
    let json = match run_pw_dump(PW_DUMP_TIMEOUT_GAIN_CHECK) {
        Ok(j) => j,
        Err(e) => {
            log::warn!("Gain integrity: {}", e);
            gain_integrity_state.borrow_mut().record_failure(e);
            // No read: the limiter state is unknown, not the last result.
            *limiter.2.borrow_mut() = None;
            return;
        }
    };
    let json_str = json.as_str();

    // UX r2 b8717e63 indicators: the limiter guard on the same read, so the
    // web UI shows a missing or mismatched limiter without an Open attempt.
    let (limiter_record, coeffs, limiter_check, limiter_gen, last_writes) = limiter;
    if limiter_record.is_some() {
        match limiter_verdict(limiter_record, coeffs, json_str, None) {
            Ok(plan) => {
                // F-348 (Arch): no writes here; the running th/clamp/delay
                // must still be what GM last wrote (or the boot values).
                let drift = match (limiter_record, limiter_guard::parse_pw_dump_params(json_str)) {
                    (Some(Ok(shipped)), Ok(v)) => {
                        let params: std::collections::BTreeMap<String, f64> = v.into_iter().collect();
                        let cid = graph.borrow().node_by_name(watchdog::CONVOLVER_NODE_NAME).map(|c| c.id);
                        let last = match (&*last_writes.borrow(), cid) {
                            (Some((id, w)), Some(c)) if *id == c => Some(w.clone()),
                            _ => None,
                        };
                        match last {
                            Some(w) => open_guard::check_drift(&w, &params),
                            // AD N1 (team-lead option 2): nothing written since
                            // GM's start: the boot values (fresh PipeWire) or the
                            // current plan (a GM-only restart). GM rebuilds its
                            // expected values from the plan; it writes nothing.
                            None => {
                                let boot = open_guard::boot_writes(shipped, &params);
                                let planned = plan.as_ref().map(|p| p.writes.clone());
                                let mut cands: Vec<&[open_guard::Write]> = vec![&boot];
                                if let Some(w) = planned.as_ref() {
                                    cands.push(w);
                                }
                                match open_guard::check_drift_any(&cands, &params) {
                                    Ok(1) => {
                                        if let (Some(c), Some(w)) = (cid, planned) {
                                            *last_writes.borrow_mut() = Some((c, w));
                                        }
                                        Ok(())
                                    }
                                    Ok(_) => Ok(()),
                                    Err(e) => Err(e),
                                }
                            }
                        }
                    }
                    _ => Ok(()),
                };
                *limiter_check.borrow_mut() = Some(drift);
                if let Some(p) = plan {
                    *limiter_gen.borrow_mut() = Some(p.gen);
                }
            }
            Err(e) => *limiter_check.borrow_mut() = Some(Err(e)),
        }
    }

    // F-320 E c2: a closed gate (closed at read start and still closed)
    // with Mult != 0 or Add != 0 on any gain: write 0 on all 8, the gate
    // stays closed and reads "unknown" until the read-back. Only while the
    // startup zeroing is confirmed (before that, c1 owns the gains). Never
    // a non-zero write.
    if gate_zero.borrow().confirmed() {
        if let Ok(Some(levels)) = gate_zero::parse_pw_dump_levels(json_str) {
            if gate_zero::closed_gate_gain_found(closed_at_read_start, !*gate_open.borrow(), &levels) {
                // UX r2 (b+): a warning on every re-zero, with each value.
                log::warn!(
                    "closed-gate gain found: {} with the gate closed; writing 0 on all 8",
                    gate_zero::nonzero_detail(&levels),
                );
                // AE (b++): the close reason, shown in the existing gate
                // state line until the next open.
                let at_ms = std::time::SystemTime::now()
                    .duration_since(std::time::UNIX_EPOCH)
                    .map(|d| d.as_millis() as u64)
                    .unwrap_or(0);
                let reason = gate_zero::rezero_close_reason(&levels, at_ms);
                let _ = event_tx.send(rpc::GraphEvent::GateClosed { reason: reason.text.clone() });
                *close_reason.borrow_mut() = Some(reason);
                let g = graph.borrow();
                let names = gate_zero::mute_names(levels.iter().map(|l| l.name.as_str()));
                if !zero_named_gains(reg_handle, &g, &names) {
                    log::error!("closed-gate gain found: a zero write failed; retrying on the next tick");
                }
                drop(g);
                gate_zero.borrow_mut().zeros_written_after_finding();
            }
        }
    }

    let gains = match gain_integrity::parse_pw_dump_gains(json_str) {
        Ok(g) => g,
        Err(e) => {
            log::warn!("Gain integrity: parse error: {}", e);
            gain_integrity_state.borrow_mut().record_failure(e);
            return;
        }
    };

    let result = gain_integrity_state.borrow_mut().check(&gains);

    match result {
        gain_integrity::GainCheckResult::Violation { ref violating, .. } => {
            // Trigger watchdog safety mute.
            log::error!(
                "GAIN INTEGRITY VIOLATION: Mult > 1.0 on {} node(s) — triggering safety mute",
                violating.len(),
            );

            // Emit violation event.
            let _ = event_tx.send(rpc::GraphEvent::GainIntegrityViolation {
                violating: violating.clone(),
            });

            // Trigger watchdog mute via the same mechanism as T-044-4.
            // Set Mult=0.0 on all gain builtins inside the convolver node
            // using prefixed param names (e.g., "gain_left_hp:Mult").
            let g = graph.borrow();
            let convolver_id = g.node_by_name(watchdog::CONVOLVER_NODE_NAME).map(|c| c.id);
            drop(g);
            if let Some(id) = convolver_id {
                log::error!("GAIN INTEGRITY: zeroing every gain stage (convolver node {})", id);
                zero_every_gain(reg_handle, id);
            } else {
                log::error!("GAIN INTEGRITY: Convolver node not found — cannot mute gain params");
            }

            // D-063: Close the audio gate to keep state consistent.
            // After gain integrity mute, get_gate must report closed.
            // Operator must re-open the gate explicitly after investigation.
            if *gate_open.borrow() {
                *gate_open.borrow_mut() = false;
                log::error!("GAIN INTEGRITY: Gate closed (gain integrity violation)");
                let _ = event_tx.send(rpc::GraphEvent::GateClosed {
                    reason: "gain integrity violation".to_string(),
                });
            }
        }
        gain_integrity::GainCheckResult::AllOk { .. } => {
            log::debug!("Gain integrity check passed");
        }
        gain_integrity::GainCheckResult::MissingNodes { ref missing } => {
            // Watchdog T-044-4 handles missing nodes — just log here.
            log::debug!("Gain integrity: {} gain nodes missing (watchdog handles)", missing.len());
        }
        gain_integrity::GainCheckResult::CheckFailed { .. } => {
            // Already logged by record_failure.
        }
    }
}

/// Parse `clock.xrun-count` from `pw-cli info` output.
///
/// Only matches lines containing `xrun-count` specifically — NOT
/// `clock.xrun-delay` or `clock.xrun-last-size`, which contain
/// nanosecond/sample values that would wildly inflate the count.
///
/// Returns 0 if no xrun-count line is found.
#[cfg(any(feature = "pipewire-backend", test))]
fn parse_xrun_count(pw_cli_output: &str) -> u64 {
    for line in pw_cli_output.lines() {
        let trimmed = line.trim();
        if trimmed.contains("xrun-count") {
            // Parse lines like: clock.xrun-count = "7"
            if let Some(eq_pos) = trimmed.find('=') {
                let val_str = trimmed[eq_pos + 1..].trim().trim_matches('"');
                if let Ok(v) = val_str.parse::<u64>() {
                    return v;
                }
            }
        }
    }
    0
}

/// Set PipeWire quantum for the given mode (F-230, F-249).
///
/// GM is the single authority for quantum in all modes: 256 everywhere
/// (~5.3ms PA path). DJ mode used to force 1024; on the Pi 5 the USBStreamer
/// runs in IRQ mode with a 256 x 2 period buffer, where a quantum larger
/// than the ALSA buffer is not a valid configuration (Arch plan r2 §3,
/// the AE's q256 acceptance). 1b already ran at 256.
///
/// F-249: Previously non-DJ modes cleared force-quantum to 0, relying on PW
/// config defaults. PipeWire may negotiate a higher quantum (e.g. 1024) when
/// force-quantum is 0, depending on the graph topology. Explicit 256 ensures
/// deterministic behavior regardless of PW negotiation.
///
/// Uses `pw-metadata -n settings 0 clock.force-quantum <value>`.
/// Errors are logged but not fatal — quantum mismatch is a performance issue,
/// not a correctness issue.
///
/// Returns the quantum on success (F-549 R2: the caller records it in the
/// graph-info cache), `None` on failure.
#[cfg(feature = "pipewire-backend")]
fn set_quantum_for_mode(mode: Mode) -> Option<u32> {
    use std::process::Command;

    let quantum = quantum_for_mode(mode);

    let quantum_str = quantum.to_string();
    match Command::new("pw-metadata")
        .args(["-n", "settings", "0", "clock.force-quantum", &quantum_str])
        .output()
    {
        Ok(output) if output.status.success() => {
            info!("F-230: Set clock.force-quantum={} for {} mode", quantum, mode);
            Some(quantum)
        }
        Ok(output) => {
            let stderr = String::from_utf8_lossy(&output.stderr);
            log::warn!(
                "F-230: pw-metadata set force-quantum={} failed (exit {}): {}",
                quantum, output.status, stderr.trim()
            );
            None
        }
        Err(e) => {
            log::warn!("F-230: pw-metadata not available: {}", e);
            None
        }
    }
}

/// The USBStreamer playback node, the graph driver (get_graph_info's
/// driver_node, F-549 R2).
#[cfg(feature = "pipewire-backend")]
const USBSTREAMER_DRIVER_PREFIX: &str = "alsa_output.usb-MiniDSP_USBStreamer";

/// The quantum GM forces for each mode (F-230, F-249).
#[cfg(any(feature = "pipewire-backend", test))]
fn quantum_for_mode(mode: Mode) -> u32 {
    // F-249: explicitly 256 instead of clearing to 0. One quantum for every
    // mode (1c q256); the match stays so a mode can differ again later.
    match mode {
        Mode::Dj | Mode::Live | Mode::Standby | Mode::Measurement => 256,
    }
}

/// Build a StateSnapshot from the current GraphState, mode, and component health.
#[cfg(feature = "pipewire-backend")]
fn build_state_snapshot(
    graph: &graph::GraphState,
    mode: Mode,
    component_registry: &lifecycle::ComponentRegistry,
) -> rpc::StateSnapshot {
    use rpc::NodeInfo as RpcNodeInfo;
    use rpc::LinkInfo as RpcLinkInfo;

    let nodes: Vec<RpcNodeInfo> = graph
        .nodes()
        .map(|n| RpcNodeInfo {
            id: n.id,
            name: n.name.clone(),
            media_class: n.media_class.clone(),
        })
        .collect();

    let links: Vec<RpcLinkInfo> = graph
        .links()
        .map(|l| RpcLinkInfo {
            id: l.id,
            output_node: l.output_node,
            output_port: l.output_port,
            input_node: l.input_node,
            input_port: l.input_port,
        })
        .collect();

    let devices: std::collections::HashMap<String, String> = component_registry
        .all_health()
        .into_iter()
        .map(|(name, health)| (name.to_string(), health.as_str().to_string()))
        .collect();

    rpc::StateSnapshot {
        mode: mode.to_string(),
        nodes,
        links,
        devices,
        gate_open: false,
        // Set by GetState from the gate-zero state (F-320 E).
        gate_state: "unknown".to_string(),
        close_reason: None,
        close_reason_code: None,
        close_reason_channels: Vec::new(),
        close_reason_at_ms: None,
        venue_loaded: false,
        persisted_venue: None,
        quantum: 0,
        // Set by GetState (limiter_guard::status_json).
        limiter: serde_json::Value::Null,
    }
}

// ---------------------------------------------------------------------------
// Entry point
// ---------------------------------------------------------------------------

#[cfg(feature = "pipewire-backend")]
fn main() {
    use std::sync::mpsc;
    use rpc::{RpcCommand, GraphEvent};

    let args = Args::parse();

    // Initialize logging (SEC-GM-02: avoid std::env::set_var, unsafe in Rust 2024).
    env_logger::Builder::from_env(
        env_logger::Env::default().default_filter_or(&args.log_level),
    )
    .init();

    let listen_addr = parse_listen_addr(&args.listen).unwrap_or_else(|e| {
        eprintln!("Error: {}", e);
        std::process::exit(1);
    });
    let initial_mode: Mode = args.mode.parse().unwrap_or_else(|e: String| {
        eprintln!("Error: {}", e);
        std::process::exit(1);
    });

    // Parse speaker layout from CLI args.
    let sub_ch: Vec<u32> = args.sub_channels.split(',')
        .map(|s| s.trim().parse().expect("invalid sub channel number"))
        .collect();
    let speaker_layout = SpeakerLayout::from_profile(args.speaker_channels, sub_ch);

    info!("pi4audio-graph-manager starting");
    info!("RPC listen address: {}", listen_addr);
    info!("Initial mode: {}", initial_mode);
    info!(
        "Speaker layout: {} channels, subs {:?}",
        speaker_layout.num_speaker_channels, speaker_layout.sub_channels,
    );

    // Shutdown flag — set by SIGINT/SIGTERM handler.
    let shutdown = Arc::new(AtomicBool::new(false));

    // Register signal handlers.
    {
        let shutdown = shutdown.clone();
        signal_hook::flag::register(signal_hook::consts::SIGINT, shutdown.clone())
            .expect("Failed to register SIGINT handler");
        signal_hook::flag::register(signal_hook::consts::SIGTERM, shutdown)
            .expect("Failed to register SIGTERM handler");
    }

    // Create cross-thread channels.
    // cmd: RPC thread → PW thread (commands with one-shot reply channels).
    // event: PW thread → RPC thread (push events broadcast to all clients).
    let (cmd_tx, cmd_rx) = mpsc::channel::<RpcCommand>();
    let (event_tx, event_rx) = mpsc::channel::<GraphEvent>();

    // Start RPC server thread BEFORE PW loop. The RPC thread owns
    // cmd_tx (sends commands) and event_rx (broadcasts events).
    let _rpc_handle = rpc::start_rpc_thread(
        &listen_addr,
        &initial_mode.to_string(),
        cmd_tx,
        event_rx,
        shutdown.clone(),
        args.port_file,
    );

    // Run PipeWire main loop (blocks until shutdown). The PW thread
    // owns cmd_rx (receives commands) and event_tx (emits events).
    let mixxx_ports: MixxxPorts = args.mixxx_ports.parse().unwrap_or_else(|e: String| {
        eprintln!("Error: {}", e);
        std::process::exit(1);
    });
    info!("Mixxx port naming: {:?}", mixxx_ports);

    // Limiter r4: an unreadable record does not stop GM; every open_gate is
    // then refused with the reason (fail closed).
    let limiter_record = args.limiter_record.as_deref().map(|p| {
        let r = limiter_guard::LimiterRecord::load(p);
        match &r {
            Ok(rec) => info!("Limiter record {}: {} instance(s), profile {}", p, rec.instances.len(), rec.profile),
            Err(e) => log::error!("Limiter record: {} (open_gate will be refused)", e),
        }
        r
    });
    let coeffs = match (args.coeffs_dir.as_deref(), args.coeffs_loaded.as_deref()) {
        (Some(d), Some(m)) => {
            info!("Limiter guard filters: {} (loaded marker {})", d, m);
            Some((std::path::PathBuf::from(d), std::path::PathBuf::from(m)))
        }
        (None, None) => None,
        _ => {
            eprintln!("Error: --coeffs-dir and --coeffs-loaded go together");
            std::process::exit(1);
        }
    };
    // F-348 (AE N1): the open_gate path without a record or store is a dev
    // path only. Without --no-limiter-guard it is unreachable: the missing
    // piece becomes an unreadable record, so every open_gate is refused.
    let limiter_record = guard_config(limiter_record, coeffs.is_some(), args.no_limiter_guard);

    run_pipewire(initial_mode, speaker_layout, mixxx_ports, limiter_record, coeffs, cmd_rx, event_tx, shutdown);

    info!("pi4audio-graph-manager exited");
}

#[cfg(not(feature = "pipewire-backend"))]
fn main() {
    eprintln!("pi4audio-graph-manager requires the pipewire-backend feature (Linux only).");
    eprintln!("On macOS, run: cargo test --no-default-features");
    std::process::exit(1);
}

// ===========================================================================
// Tests
// ===========================================================================

#[cfg(test)]
mod tests {
    use super::*;

    // F-549 R2 (team-lead, Architect): no graph-info polling. GM spawns
    // pw-dump in ONE place (run_pw_dump), called by the 30-s gain-integrity
    // check (TS child, Architect: follow-up to events) and on demand by the
    // limiter gate guard on open_gate, and by the F-320 E gate-zero
    // read-back (only until the gate state is confirmed, then idle);
    // pw-metadata only to set the quantum on a mode change; there is no
    // graph-info timer any more.
    #[test]
    fn no_graph_info_polling_subprocesses() {
        let src = include_str!("main.rs");
        let count = |needle: &str| src.matches(needle).count();
        // Each needle is split so this test's own text does not match.
        let dump = ["output_with_timeout(", "\"pw-dump\""].concat();
        let meta = ["Command::new(", "\"pw-metadata\")"].concat();
        assert_eq!(count(&dump), 1, "one pw-dump spawn site (run_pw_dump)");
        // F-590: never an unbounded pw-dump spawn.
        assert_eq!(count(&["Command::new(", "\"pw-dump\")"].concat()), 0);
        assert_eq!(count(&meta), 1, "only set_quantum_for_mode's pw-metadata");
        assert_eq!(count(&["fn ", "update_graph_info_cache"].concat()), 0);
        assert_eq!(count(&["_graph_info", "_timer"].concat()), 0);
        let gain_fn = src.find(&["fn ", "run_pw_dump"].concat()).unwrap();
        let q_fn = src.find(&["fn ", "set_quantum_for_mode"].concat()).unwrap();
        let d = src.find(&dump).unwrap();
        let m = src.find(&meta).unwrap();
        assert!(d > gain_fn, "pw-dump spawn lives in run_pw_dump");
        let callers = count(&["run_pw", "_dump(PW_DUMP_TIMEOUT_"].concat());
        assert_eq!(callers, 5,
            "the gain check, the open_gate guard, the gate-zero read-back, zero_every_gain's \
             discovery (F-348 add-2) and the open_gate read-back (F-348 e), each with a timeout");
        assert!(m > q_fn, "pw-metadata spawn lives in set_quantum_for_mode");
    }

    #[test]
    fn without_record_or_store_open_gate_is_refused_unless_dev_flag() {
        let rec = || Some(limiter_guard::LimiterRecord::parse(
            include_str!("../tests/fixtures/limiter-record.json")));
        // The Pi: record + store -> the record as is.
        assert!(matches!(guard_config(rec(), true, false), Some(Ok(_))));
        // No record, or a record without the store: an Err record (refused).
        assert!(guard_config(None, true, false).unwrap().unwrap_err().starts_with("no --limiter-record"));
        assert!(guard_config(rec(), false, false).unwrap().unwrap_err().starts_with("no --coeffs-dir"));
        // Dev stacks only: the flag keeps the old behaviour.
        assert!(guard_config(None, false, true).is_none());
        assert!(matches!(guard_config(rec(), false, true), Some(Ok(_))));
    }

    #[test]
    fn quantum_for_mode_256_in_every_mode() {
        for m in Mode::ALL {
            assert_eq!(quantum_for_mode(m), 256, "mode {}", m);
        }
    }

    #[test]
    fn parse_mode_valid() {
        assert_eq!("standby".parse::<Mode>().unwrap(), Mode::Standby);
        assert_eq!("dj".parse::<Mode>().unwrap(), Mode::Dj);
        assert_eq!("live".parse::<Mode>().unwrap(), Mode::Live);
        assert_eq!("measurement".parse::<Mode>().unwrap(), Mode::Measurement);
    }

    #[test]
    fn parse_mode_invalid() {
        assert!("unknown".parse::<Mode>().is_err());
        assert!("".parse::<Mode>().is_err());
    }

    #[test]
    fn parse_listen_addr_with_prefix() {
        assert_eq!(
            parse_listen_addr("tcp:127.0.0.1:4002").unwrap(),
            "127.0.0.1:4002"
        );
    }

    #[test]
    fn parse_listen_addr_without_prefix() {
        assert_eq!(
            parse_listen_addr("127.0.0.1:4002").unwrap(),
            "127.0.0.1:4002"
        );
    }

    // -----------------------------------------------------------------------
    // SEC-GM-01: loopback binding validation
    // -----------------------------------------------------------------------

    #[test]
    fn parse_listen_addr_accepts_ipv6_loopback() {
        assert_eq!(
            parse_listen_addr("tcp:[::1]:4002").unwrap(),
            "[::1]:4002"
        );
    }

    #[test]
    fn parse_listen_addr_accepts_localhost() {
        assert_eq!(
            parse_listen_addr("tcp:localhost:4002").unwrap(),
            "localhost:4002"
        );
    }

    #[test]
    fn parse_listen_addr_rejects_all_interfaces() {
        let result = parse_listen_addr("tcp:0.0.0.0:4002");
        assert!(result.is_err());
        assert!(result.unwrap_err().contains("SEC-GM-01"));
    }

    #[test]
    fn parse_listen_addr_rejects_lan_ip() {
        let result = parse_listen_addr("tcp:192.168.1.100:4002");
        assert!(result.is_err());
        assert!(result.unwrap_err().contains("SEC-GM-01"));
    }

    #[test]
    fn parse_listen_addr_rejects_wildcard_ipv6() {
        let result = parse_listen_addr("tcp:[::]:4002");
        assert!(result.is_err());
        assert!(result.unwrap_err().contains("SEC-GM-01"));
    }

    #[test]
    fn parse_listen_addr_rejects_bare_wildcard() {
        let result = parse_listen_addr("0.0.0.0:4002");
        assert!(result.is_err());
    }

    #[test]
    fn shutdown_flag_default_false() {
        let flag = Arc::new(AtomicBool::new(false));
        assert!(!flag.load(Ordering::Relaxed));
    }

    #[test]
    fn shutdown_flag_can_be_set() {
        let flag = Arc::new(AtomicBool::new(false));
        flag.store(true, Ordering::Relaxed);
        assert!(flag.load(Ordering::Relaxed));
    }

    // -----------------------------------------------------------------------
    // parse_xrun_count (F-092)
    // -----------------------------------------------------------------------

    #[test]
    fn parse_xrun_count_extracts_count() {
        let output = r#"
        id: 42, type: PipeWire:Interface:Node/3
          clock.quantum = "1024"
          clock.rate = "48000"
          clock.xrun-count = "7"
          clock.xrun-delay = "12345"
          clock.xrun-last-size = "256"
        "#;
        assert_eq!(parse_xrun_count(output), 7);
    }

    #[test]
    fn parse_xrun_count_ignores_delay_and_size() {
        // Verify we don't sum xrun-delay (ns) or xrun-last-size
        let output = r#"
          clock.xrun-delay = "9999999"
          clock.xrun-last-size = "512"
        "#;
        assert_eq!(parse_xrun_count(output), 0);
    }

    #[test]
    fn parse_xrun_count_zero_when_no_xruns() {
        let output = r#"
        id: 42, type: PipeWire:Interface:Node/3
          clock.quantum = "1024"
          clock.rate = "48000"
        "#;
        assert_eq!(parse_xrun_count(output), 0);
    }

    #[test]
    fn parse_xrun_count_handles_zero_value() {
        let output = "  clock.xrun-count = \"0\"\n";
        assert_eq!(parse_xrun_count(output), 0);
    }

    #[test]
    fn parse_xrun_count_handles_large_value() {
        let output = "  clock.xrun-count = \"42387\"\n";
        assert_eq!(parse_xrun_count(output), 42387);
    }

    #[test]
    fn parse_xrun_count_empty_output() {
        assert_eq!(parse_xrun_count(""), 0);
    }

    #[test]
    fn parse_xrun_count_realistic_multi_node_aggregation() {
        // Simulate summing across 3 nodes like the real code does
        let node1 = "  clock.xrun-count = \"3\"\n  clock.xrun-delay = \"999999\"\n";
        let node2 = "  clock.xrun-count = \"0\"\n";
        let node3 = "  clock.xrun-count = \"12\"\n  clock.xrun-delay = \"555555\"\n";
        let total: u64 = [node1, node2, node3]
            .iter()
            .map(|s| parse_xrun_count(s))
            .sum();
        assert_eq!(total, 15);
    }
}
