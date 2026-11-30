//! Venue profile loading and management.
//!
//! A venue profile defines per-channel gain, delay, and coefficient settings
//! for a specific venue or configuration scenario.  Profiles are stored as
//! YAML files in the `configs/venues/` directory.
//!
//! ## YAML schema
//!
//! ```yaml
//! name: "local-demo"
//! description: "Local development and testing"
//! channels:
//!   1_sat_l:
//!     gain_db: -20
//!     delay_ms: 0
//!     coefficients: "dirac.wav"
//!   # ... 8 channels total
//! ```
//!
//! ## Safety
//!
//! - D-009: Gain Mult hard cap at 1.0 (0 dB).  Any `gain_db > 0` is clamped.
//! - D-063: All 8 channels must be present in a valid venue profile.

use std::collections::BTreeMap;
use std::path::{Path, PathBuf};

use serde::{Deserialize, Serialize};

// ---------------------------------------------------------------------------
// Channel names (canonical order, matches GAIN_PARAM_NAMES in watchdog.rs)
// ---------------------------------------------------------------------------

/// The 8 channel keys expected in every venue profile, in canonical order.
pub const CHANNEL_NAMES: &[&str] = &[
    "1_sat_l",
    "2_sat_r",
    "3_sub1_lp",
    "4_sub2_lp",
    "5_eng_l",
    "6_eng_r",
    "7_iem_l",
    "8_iem_r",
];

/// Maps channel keys to the gain builtin param names used by pw-cli.
/// Order matches `CHANNEL_NAMES` and `watchdog::GAIN_PARAM_NAMES`.
pub const GAIN_PARAM_NAMES: &[&str] = &[
    "gain_left_hp",
    "gain_right_hp",
    "gain_sub1_lp",
    "gain_sub2_lp",
    "gain_hp_l",
    "gain_hp_r",
    "gain_iem_l",
    "gain_iem_r",
];

// ---------------------------------------------------------------------------
// Data types
// ---------------------------------------------------------------------------

/// A single channel's configuration within a venue profile.
#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct ChannelConfig {
    pub gain_db: f64,
    pub delay_ms: f64,
    pub coefficients: String,
}

/// A complete venue profile parsed from YAML.
#[derive(Debug, Clone, Deserialize, Serialize)]
pub struct VenueProfile {
    pub name: String,
    #[serde(default)]
    pub description: String,
    pub channels: BTreeMap<String, ChannelConfig>,
}

/// Summary of a venue (for list_venues response).
#[derive(Debug, Clone, Serialize)]
pub struct VenueSummary {
    pub name: String,
    pub description: String,
}

// ---------------------------------------------------------------------------
// Gain conversion
// ---------------------------------------------------------------------------

/// Convert dB to linear multiplier: `10^(gain_db / 20)`.
///
/// D-009: Hard cap at 1.0 (0 dB).  Any positive gain_db is clamped to 0 dB.
pub fn gain_db_to_linear(gain_db: f64) -> f64 {
    if gain_db <= -120.0 {
        return 0.0;
    }
    let linear = 10.0_f64.powf(gain_db / 20.0);
    if linear > 1.0 {
        1.0
    } else {
        linear
    }
}

// ---------------------------------------------------------------------------
// Venue name persistence (US-123)
// ---------------------------------------------------------------------------

/// Directory for persistent state that survives reboots.
const STATE_DIR: &str = "/var/lib/pi4audio";

/// State file for the last-used venue name.
const LAST_VENUE_FILE: &str = "last-venue";

/// Resolve the state directory path.
///
/// Uses `PI4AUDIO_STATE_DIR` env var if set, otherwise falls back to
/// `/var/lib/pi4audio`. Call once at startup and pass the result through.
pub fn state_dir() -> PathBuf {
    if let Ok(dir) = std::env::var("PI4AUDIO_STATE_DIR") {
        PathBuf::from(dir)
    } else {
        PathBuf::from(STATE_DIR)
    }
}

/// Persist the venue name to disk via atomic write (US-123 AC #4).
///
/// Writes to a temp file, fsyncs, then renames — crash-safe.
/// Creates a `.bak` backup of the previous file before overwriting.
/// Errors are logged but not fatal (venue persistence is best-effort).
pub fn persist_venue_name(name: &str, dir: &Path) {
    let path = dir.join(LAST_VENUE_FILE);
    let tmp_path = dir.join(format!("{}.tmp", LAST_VENUE_FILE));
    let bak_path = dir.join(format!("{}.bak", LAST_VENUE_FILE));

    // Create state dir if missing (may not exist on first run).
    if let Err(e) = std::fs::create_dir_all(&dir) {
        log::warn!("US-123: cannot create state dir {:?}: {}", dir, e);
        return;
    }

    // Backup existing file before overwriting.
    if path.exists() {
        if let Err(e) = std::fs::copy(&path, &bak_path) {
            log::warn!("US-123: backup copy failed: {}", e);
        }
    }

    // Atomic write: temp file -> fsync -> rename.
    match std::fs::File::create(&tmp_path) {
        Ok(mut f) => {
            use std::io::Write;
            if let Err(e) = f.write_all(name.as_bytes()) {
                log::warn!("US-123: write failed: {}", e);
                return;
            }
            if let Err(e) = f.sync_all() {
                log::warn!("US-123: fsync failed: {}", e);
                return;
            }
        }
        Err(e) => {
            log::warn!("US-123: create temp file failed: {}", e);
            return;
        }
    }

    if let Err(e) = std::fs::rename(&tmp_path, &path) {
        log::warn!("US-123: rename failed: {}", e);
        return;
    }

    log::info!("US-123: persisted venue name '{}' to {:?}", name, path);
}

/// Load the persisted venue name from disk (US-123 AC #5).
///
/// Reads the primary file; falls back to `.bak` if missing or corrupt.
/// Returns None on first boot or if both files are missing/empty.
pub fn load_persisted_venue(dir: &Path) -> Option<String> {
    let path = dir.join(LAST_VENUE_FILE);
    let bak_path = dir.join(format!("{}.bak", LAST_VENUE_FILE));

    // Try primary file.
    if let Ok(content) = std::fs::read_to_string(&path) {
        let name = content.trim().to_string();
        if !name.is_empty() {
            log::info!("US-123: loaded persisted venue '{}' from {:?}", name, path);
            return Some(name);
        }
    }

    // Fallback to backup.
    if let Ok(content) = std::fs::read_to_string(&bak_path) {
        let name = content.trim().to_string();
        if !name.is_empty() {
            log::warn!("US-123: primary state file missing, loaded venue '{}' from backup", name);
            return Some(name);
        }
    }

    log::info!("US-123: no persisted venue found (first boot)");
    None
}

// ---------------------------------------------------------------------------
// Default venue on first boot (US-113, opt-in since F-465)
// ---------------------------------------------------------------------------

/// Env var naming the venue to load on first boot. There is no built-in
/// default (F-465, AE 013d2fa8 (B)3): unset means no venue at startup.
pub const DEFAULT_VENUE_ENV: &str = "PI4AUDIO_DEFAULT_VENUE";

/// Validate a venue name: alphanumeric, hyphens, and underscores only.
///
/// Rejects path separators, dots, spaces, and other special characters.
/// This is a defense-in-depth measure — `find_venue()` matches by YAML
/// `name` field, not by filename, so path traversal is not possible via
/// the current lookup. But a future refactor could change that.
pub fn validate_venue_name(name: &str) -> Result<(), String> {
    if name.is_empty() {
        return Err("venue name is empty".to_string());
    }
    if name.len() > 128 {
        return Err(format!("venue name too long ({} chars, max 128)", name.len()));
    }
    for ch in name.chars() {
        if !ch.is_ascii_alphanumeric() && ch != '-' && ch != '_' {
            return Err(format!(
                "venue name contains invalid character '{}' (allowed: a-z, A-Z, 0-9, -, _)",
                ch,
            ));
        }
    }
    Ok(())
}

/// Read the first-boot default venue name from `PI4AUDIO_DEFAULT_VENUE`.
///
/// Call once at startup and pass the result through.
pub fn default_venue_from_env() -> Option<String> {
    std::env::var(DEFAULT_VENUE_ENV).ok()
}

/// Load the default venue on first boot (US-113).
///
/// When `load_persisted_venue()` returns `None`, this function:
/// 1. Returns `Ok(None)` if no default is configured (nothing persisted)
/// 2. Validates the name, finds and validates the venue profile
/// 3. Persists the venue name (so subsequent boots use normal restore)
/// 4. Returns the venue name (NOT the gains — gate stays CLOSED per D-063)
///
/// The caller stores the venue name in `active_venue` and computes
/// `pending_gains`, but does NOT open the gate. The operator must
/// explicitly call `open_gate` after confirming the venue.
pub fn load_default_venue(
    default_name: Option<&str>,
    venues_dir: &Path,
    state_dir: &Path,
) -> Result<Option<String>, String> {
    let Some(name) = default_name else {
        return Ok(None);
    };
    validate_venue_name(name)?;

    // Verify the venue profile actually exists and parses.
    let _profile = find_venue(venues_dir, name)?;

    // Persist so subsequent boots use the normal restore path.
    persist_venue_name(name, state_dir);

    log::info!(
        "US-113: loaded default venue '{}' on first boot (source: {})",
        name, DEFAULT_VENUE_ENV,
    );

    Ok(Some(name.to_string()))
}

// ---------------------------------------------------------------------------
// Startup venue state (US-123 restore, US-113 default, D-063 gate)
// ---------------------------------------------------------------------------

/// Venue state GM starts with.
#[derive(Debug, PartialEq)]
pub struct StartupVenue {
    pub active_venue: Option<String>,
    pub pending_gains: Vec<(String, f64)>,
    /// D-063: always closed at startup; only `open_gate` opens it.
    pub gate_open: bool,
}

/// Resolve the startup venue: the persisted venue (US-123), else the
/// opt-in default (US-113). A venue is active only if its profile loads
/// (F-465): on a lookup failure the venue is `None` and the persisted
/// file is left as it is. Gains stay pending; nothing is applied here.
pub fn resolve_startup_venue(
    venues_dir: &Path,
    state_dir: &Path,
    default_name: Option<&str>,
) -> StartupVenue {
    let mut venue = None;
    let mut gains = Vec::new();
    match load_persisted_venue(state_dir) {
        Some(name) => match find_venue(venues_dir, &name) {
            Ok(profile) => {
                gains = venue_gains(&profile);
                venue = Some(name);
            }
            Err(e) => log::warn!("US-123: persisted venue '{}' not found: {} — starting with no venue", name, e),
        },
        None => match load_default_venue(default_name, venues_dir, state_dir) {
            Ok(None) => log::info!("US-113: no persisted venue and {} unset — starting with no venue", DEFAULT_VENUE_ENV),
            Ok(Some(name)) => match find_venue(venues_dir, &name) {
                Ok(profile) => {
                    gains = venue_gains(&profile);
                    venue = Some(name);
                }
                Err(e) => log::warn!("US-113: default venue '{}' profile error: {} — starting with no venue", name, e),
            },
            Err(e) => log::warn!("US-113: failed to load default venue: {} — starting with no venue", e),
        },
    }
    StartupVenue { active_venue: venue, pending_gains: gains, gate_open: false }
}

/// D-063 `open_gate` preconditions: a loaded venue and a closed gate.
pub fn open_gate_precheck(pending_gains: &[(String, f64)], gate_open: bool) -> Result<(), String> {
    if pending_gains.is_empty() {
        return Err("no venue loaded".to_string());
    }
    if gate_open {
        return Err("gate already open".to_string());
    }
    Ok(())
}

// ---------------------------------------------------------------------------
// Loading
// ---------------------------------------------------------------------------

/// Default venues directory relative to project root.
const DEFAULT_VENUES_DIR: &str = "configs/venues";

/// Resolve the venues directory path.
///
/// Uses `PI4AUDIO_VENUES_DIR` env var if set, otherwise falls back to
/// `configs/venues` relative to the working directory.
pub fn venues_dir() -> PathBuf {
    if let Ok(dir) = std::env::var("PI4AUDIO_VENUES_DIR") {
        PathBuf::from(dir)
    } else {
        PathBuf::from(DEFAULT_VENUES_DIR)
    }
}

/// List all venue profiles found in the venues directory.
///
/// Returns a sorted list of venue summaries (name + description).
/// Silently skips files that fail to parse.
pub fn list_venues(dir: &Path) -> Vec<VenueSummary> {
    let mut venues = Vec::new();

    let entries = match std::fs::read_dir(dir) {
        Ok(e) => e,
        Err(e) => {
            log::warn!("Cannot read venues directory {:?}: {}", dir, e);
            return venues;
        }
    };

    for entry in entries.flatten() {
        let path = entry.path();
        if path.extension().map_or(false, |ext| ext == "yml" || ext == "yaml") {
            match load_venue(&path) {
                Ok(profile) => {
                    venues.push(VenueSummary {
                        name: profile.name,
                        description: profile.description,
                    });
                }
                Err(e) => {
                    log::warn!("Skipping venue file {:?}: {}", path, e);
                }
            }
        }
    }

    venues.sort_by(|a, b| a.name.cmp(&b.name));
    venues
}

/// Load and validate a single venue profile from a YAML file.
pub fn load_venue(path: &Path) -> Result<VenueProfile, String> {
    let content = std::fs::read_to_string(path)
        .map_err(|e| format!("read error: {}", e))?;
    parse_venue(&content)
}

/// Parse and validate a venue profile from a YAML string.
pub fn parse_venue(yaml: &str) -> Result<VenueProfile, String> {
    let profile: VenueProfile = serde_yaml::from_str(yaml)
        .map_err(|e| format!("YAML parse error: {}", e))?;

    // Validate: all 8 channels must be present.
    for name in CHANNEL_NAMES {
        if !profile.channels.contains_key(*name) {
            return Err(format!("missing channel: {}", name));
        }
    }

    Ok(profile)
}

/// Find a venue profile by name in the venues directory.
///
/// Scans all `.yml`/`.yaml` files and returns the first match.
pub fn find_venue(dir: &Path, name: &str) -> Result<VenueProfile, String> {
    let entries = std::fs::read_dir(dir)
        .map_err(|e| format!("cannot read venues directory: {}", e))?;

    for entry in entries.flatten() {
        let path = entry.path();
        if path.extension().map_or(false, |ext| ext == "yml" || ext == "yaml") {
            if let Ok(profile) = load_venue(&path) {
                if profile.name == name {
                    return Ok(profile);
                }
            }
        }
    }

    Err(format!("venue not found: \"{}\"", name))
}

/// Compute the 8 linear gain values for a venue profile.
///
/// Returns `(param_name, linear_mult)` pairs in canonical channel order.
/// D-009: All values capped at 1.0.
/// F-348 (AE clarification): delays come only from the loaded generation's
/// delays.json; a venue's delay_ms is ignored. Returns the channels whose
/// delay_ms is non-zero (each logged as a warning by venue_gains).
pub fn ignored_delays(profile: &VenueProfile) -> Vec<(String, f64)> {
    let mut out: Vec<(String, f64)> = profile
        .channels
        .iter()
        .filter(|(_, c)| c.delay_ms != 0.0)
        .map(|(n, c)| (n.clone(), c.delay_ms))
        .collect();
    out.sort_by(|a, b| a.0.cmp(&b.0));
    out
}

pub fn venue_gains(profile: &VenueProfile) -> Vec<(String, f64)> {
    for (ch, d) in ignored_delays(profile) {
        log::warn!(
            "venue delay_ms {} on {} is ignored: delays come from the loaded filter generation (delays.json, F-348)",
            d, ch);
    }
    CHANNEL_NAMES
        .iter()
        .zip(GAIN_PARAM_NAMES.iter())
        .map(|(ch_name, param_name)| {
            let gain_db = profile
                .channels
                .get(*ch_name)
                .map(|c| c.gain_db)
                .unwrap_or(-60.0); // Safe fallback
            (param_name.to_string(), gain_db_to_linear(gain_db))
        })
        .collect()
}

// ---------------------------------------------------------------------------
// Tests
// ---------------------------------------------------------------------------

#[cfg(test)]
mod tests {
    use super::*;
    use std::fs;

    #[test]
    fn gain_db_to_linear_unity() {
        let result = gain_db_to_linear(0.0);
        assert!((result - 1.0).abs() < 1e-10);
    }

    #[test]
    fn gain_db_to_linear_minus_20() {
        let result = gain_db_to_linear(-20.0);
        assert!((result - 0.1).abs() < 1e-10);
    }

    #[test]
    fn gain_db_to_linear_minus_60() {
        let result = gain_db_to_linear(-60.0);
        assert!((result - 0.001).abs() < 1e-6);
    }

    #[test]
    fn gain_db_to_linear_minus_64() {
        // -64 dB = 10^(-64/20) = 10^(-3.2) ≈ 0.000631
        let result = gain_db_to_linear(-64.0);
        assert!((result - 0.000630957).abs() < 1e-6);
    }

    #[test]
    fn gain_db_to_linear_positive_capped_d009() {
        // D-009: positive gain is capped at 1.0
        let result = gain_db_to_linear(6.0);
        assert_eq!(result, 1.0);
    }

    #[test]
    fn gain_db_to_linear_large_positive_capped() {
        let result = gain_db_to_linear(20.0);
        assert_eq!(result, 1.0);
    }

    #[test]
    fn venue_delay_ms_is_ignored_and_listed() {
        let yaml = (1..=8)
            .map(|i| {
                let ch = ["1_sat_l", "2_sat_r", "3_sub1_lp", "4_sub2_lp", "5_eng_l", "6_eng_r", "7_iem_l", "8_iem_r"][i - 1];
                format!("  {}:\n    gain_db: -20\n    delay_ms: {}\n    coefficients: \"dirac.wav\"\n",
                        ch, if i == 3 { "2.5" } else { "0" })
            })
            .collect::<String>();
        let yaml = format!("name: \"d\"\ndescription: \"x\"\nchannels:\n{}", yaml);
        match parse_venue(&yaml) {
            Ok(p) => {
                assert_eq!(ignored_delays(&p), vec![("3_sub1_lp".to_string(), 2.5)]);
                // The gains do not depend on delay_ms.
                assert_eq!(venue_gains(&p).len(), GAIN_PARAM_NAMES.len());
            }
            Err(e) => panic!("{}", e),
        }
    }

    #[test]
    fn parse_valid_venue_yaml() {
        let yaml = r#"
name: "test-venue"
description: "Test venue for unit tests"
channels:
  1_sat_l:
    gain_db: -20
    delay_ms: 0
    coefficients: "dirac.wav"
  2_sat_r:
    gain_db: -20
    delay_ms: 0
    coefficients: "dirac.wav"
  3_sub1_lp:
    gain_db: -20
    delay_ms: 0
    coefficients: "dirac.wav"
  4_sub2_lp:
    gain_db: -20
    delay_ms: 0
    coefficients: "dirac.wav"
  5_eng_l:
    gain_db: 0
    delay_ms: 0
    coefficients: "dirac.wav"
  6_eng_r:
    gain_db: 0
    delay_ms: 0
    coefficients: "dirac.wav"
  7_iem_l:
    gain_db: 0
    delay_ms: 0
    coefficients: "dirac.wav"
  8_iem_r:
    gain_db: 0
    delay_ms: 0
    coefficients: "dirac.wav"
"#;
        let profile = parse_venue(yaml).unwrap();
        assert_eq!(profile.name, "test-venue");
        assert_eq!(profile.channels.len(), 8);
    }

    #[test]
    fn parse_venue_missing_channel_rejected() {
        let yaml = r#"
name: "incomplete"
description: "Missing channels"
channels:
  1_sat_l:
    gain_db: -20
    delay_ms: 0
    coefficients: "dirac.wav"
"#;
        let err = parse_venue(yaml).unwrap_err();
        assert!(err.contains("missing channel"), "Error: {}", err);
    }

    #[test]
    fn parse_venue_invalid_yaml() {
        let err = parse_venue("not: [valid: yaml: {{").unwrap_err();
        assert!(err.contains("YAML parse error"), "Error: {}", err);
    }

    #[test]
    fn venue_gains_computes_correctly() {
        let yaml = r#"
name: "gains-test"
description: "test"
channels:
  1_sat_l:
    gain_db: -60
    delay_ms: 0
    coefficients: "dirac.wav"
  2_sat_r:
    gain_db: -60
    delay_ms: 0
    coefficients: "dirac.wav"
  3_sub1_lp:
    gain_db: -64
    delay_ms: 0
    coefficients: "dirac.wav"
  4_sub2_lp:
    gain_db: -64
    delay_ms: 0
    coefficients: "dirac.wav"
  5_eng_l:
    gain_db: 0
    delay_ms: 0
    coefficients: "dirac.wav"
  6_eng_r:
    gain_db: 0
    delay_ms: 0
    coefficients: "dirac.wav"
  7_iem_l:
    gain_db: 0
    delay_ms: 0
    coefficients: "dirac.wav"
  8_iem_r:
    gain_db: 0
    delay_ms: 0
    coefficients: "dirac.wav"
"#;
        let profile = parse_venue(yaml).unwrap();
        let gains = venue_gains(&profile);
        assert_eq!(gains.len(), 8);

        // Check param names match
        assert_eq!(gains[0].0, "gain_left_hp");
        assert_eq!(gains[4].0, "gain_hp_l");
        assert_eq!(gains[7].0, "gain_iem_r");

        // Check gain values
        assert!((gains[0].1 - 0.001).abs() < 1e-6); // -60 dB
        assert!((gains[2].1 - 0.000630957).abs() < 1e-6); // -64 dB
        assert!((gains[4].1 - 1.0).abs() < 1e-10); // 0 dB
    }

    #[test]
    fn venue_gains_positive_db_capped() {
        let yaml = r#"
name: "overcook"
description: "test"
channels:
  1_sat_l:
    gain_db: 6
    delay_ms: 0
    coefficients: "dirac.wav"
  2_sat_r:
    gain_db: 6
    delay_ms: 0
    coefficients: "dirac.wav"
  3_sub1_lp:
    gain_db: 6
    delay_ms: 0
    coefficients: "dirac.wav"
  4_sub2_lp:
    gain_db: 6
    delay_ms: 0
    coefficients: "dirac.wav"
  5_eng_l:
    gain_db: 6
    delay_ms: 0
    coefficients: "dirac.wav"
  6_eng_r:
    gain_db: 6
    delay_ms: 0
    coefficients: "dirac.wav"
  7_iem_l:
    gain_db: 6
    delay_ms: 0
    coefficients: "dirac.wav"
  8_iem_r:
    gain_db: 6
    delay_ms: 0
    coefficients: "dirac.wav"
"#;
        let profile = parse_venue(yaml).unwrap();
        let gains = venue_gains(&profile);
        for (_, mult) in &gains {
            assert_eq!(*mult, 1.0, "D-009: all gains must be capped at 1.0");
        }
    }

    #[test]
    fn list_venues_reads_real_configs() {
        // Test against the actual configs/venues/ directory.
        let dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .parent()
            .unwrap()
            .join("configs/venues");

        if !dir.exists() {
            // Skip if not running from project root.
            return;
        }

        let venues = list_venues(&dir);
        assert!(venues.len() >= 3, "Expected at least 3 venue files");

        let names: Vec<_> = venues.iter().map(|v| v.name.as_str()).collect();
        assert!(names.contains(&"local-demo"), "Missing local-demo venue");
        assert!(names.contains(&"production"), "Missing production venue");
        assert!(names.contains(&"foh-passthrough"), "Missing foh-passthrough venue");
    }

    #[test]
    fn find_venue_by_name() {
        let dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .parent()
            .unwrap()
            .join("configs/venues");

        if !dir.exists() {
            return;
        }

        let profile = find_venue(&dir, "local-demo").unwrap();
        assert_eq!(profile.name, "local-demo");
        assert_eq!(profile.channels.len(), 8);
    }

    #[test]
    fn find_venue_not_found() {
        let dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .parent()
            .unwrap()
            .join("configs/venues");

        if !dir.exists() {
            return;
        }

        let err = find_venue(&dir, "nonexistent-venue").unwrap_err();
        assert!(err.contains("venue not found"), "Error: {}", err);
    }

    #[test]
    fn list_venues_empty_dir() {
        let tmp = std::env::temp_dir().join("venue_test_empty");
        let _ = fs::create_dir_all(&tmp);
        let venues = list_venues(&tmp);
        assert!(venues.is_empty());
        let _ = fs::remove_dir_all(&tmp);
    }

    #[test]
    fn list_venues_nonexistent_dir() {
        let venues = list_venues(Path::new("/tmp/venue_test_nonexistent_dir_xyz"));
        assert!(venues.is_empty());
    }

    #[test]
    fn channel_names_match_gain_param_names_count() {
        assert_eq!(CHANNEL_NAMES.len(), GAIN_PARAM_NAMES.len());
        assert_eq!(CHANNEL_NAMES.len(), 8);
    }

    // -----------------------------------------------------------------------
    // Venue persistence (US-123)
    // -----------------------------------------------------------------------

    #[test]
    fn persist_and_load_venue_name() {
        let tmp = std::env::temp_dir().join("venue_persist_test");
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(&tmp).unwrap();

        persist_venue_name("test-venue-1", &tmp);

        let loaded = load_persisted_venue(&tmp);
        assert_eq!(loaded, Some("test-venue-1".to_string()));

        // Overwrite — should create backup.
        persist_venue_name("test-venue-2", &tmp);
        let loaded = load_persisted_venue(&tmp);
        assert_eq!(loaded, Some("test-venue-2".to_string()));

        // Backup file should contain old value.
        let bak = fs::read_to_string(tmp.join("last-venue.bak")).unwrap();
        assert_eq!(bak.trim(), "test-venue-1");

        let _ = fs::remove_dir_all(&tmp);
    }

    #[test]
    fn load_persisted_venue_fallback_to_backup() {
        let tmp = std::env::temp_dir().join("venue_persist_bak_test");
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(&tmp).unwrap();

        // Write only the backup file.
        fs::write(tmp.join("last-venue.bak"), "backup-venue").unwrap();

        let loaded = load_persisted_venue(&tmp);
        assert_eq!(loaded, Some("backup-venue".to_string()));

        let _ = fs::remove_dir_all(&tmp);
    }

    #[test]
    fn load_persisted_venue_returns_none_when_empty() {
        let tmp = std::env::temp_dir().join("venue_persist_empty_test");
        let _ = fs::remove_dir_all(&tmp);
        fs::create_dir_all(&tmp).unwrap();

        let loaded = load_persisted_venue(&tmp);
        assert_eq!(loaded, None);

        let _ = fs::remove_dir_all(&tmp);
    }

    // -----------------------------------------------------------------------
    // Venue name validation (US-113)
    // -----------------------------------------------------------------------

    #[test]
    fn validate_venue_name_accepts_valid() {
        assert!(validate_venue_name("foh-passthrough").is_ok());
        assert!(validate_venue_name("local-demo").is_ok());
        assert!(validate_venue_name("production").is_ok());
        assert!(validate_venue_name("my_venue_2").is_ok());
        assert!(validate_venue_name("ABC123").is_ok());
    }

    #[test]
    fn validate_venue_name_rejects_empty() {
        let err = validate_venue_name("").unwrap_err();
        assert!(err.contains("empty"), "Error: {}", err);
    }

    #[test]
    fn validate_venue_name_rejects_path_traversal() {
        let err = validate_venue_name("../../../etc/passwd").unwrap_err();
        assert!(err.contains("invalid character"), "Error: {}", err);
    }

    #[test]
    fn validate_venue_name_rejects_path_separator() {
        assert!(validate_venue_name("foo/bar").is_err());
        assert!(validate_venue_name("foo\\bar").is_err());
    }

    #[test]
    fn validate_venue_name_rejects_dots() {
        assert!(validate_venue_name("foo.bar").is_err());
        assert!(validate_venue_name("..").is_err());
    }

    #[test]
    fn validate_venue_name_rejects_spaces() {
        assert!(validate_venue_name("foo bar").is_err());
    }

    #[test]
    fn validate_venue_name_rejects_too_long() {
        let long_name = "a".repeat(129);
        let err = validate_venue_name(&long_name).unwrap_err();
        assert!(err.contains("too long"), "Error: {}", err);
    }

    // -----------------------------------------------------------------------
    // Default venue loading (US-113, opt-in since F-465)
    // -----------------------------------------------------------------------

    /// Fresh temp dir for one test.
    fn fresh_dir(name: &str) -> PathBuf {
        let dir = std::env::temp_dir().join(name);
        let _ = fs::remove_dir_all(&dir);
        fs::create_dir_all(&dir).unwrap();
        dir
    }

    /// Venues dir holding one valid 8-channel venue at -20 dB.
    fn test_venues_dir(name: &str, venue_name: &str) -> PathBuf {
        let dir = fresh_dir(name);
        let mut yaml = format!("name: \"{}\"\ndescription: \"F-465 test\"\nchannels:\n", venue_name);
        for ch in ["1_sat_l", "2_sat_r", "3_sub1_lp", "4_sub2_lp", "5_eng_l", "6_eng_r", "7_iem_l", "8_iem_r"] {
            yaml.push_str(&format!("  {}:\n    gain_db: -20\n    delay_ms: 0\n    coefficients: \"dirac.wav\"\n", ch));
        }
        fs::write(dir.join(format!("{}.yml", venue_name)), yaml).unwrap();
        dir
    }

    // F-465 test (1): no default configured -> no venue, nothing persisted.
    #[test]
    fn load_default_venue_unset_is_none() {
        let venues_dir = test_venues_dir("f465_t1_venues", "f465-venue");
        let state_dir = fresh_dir("f465_t1_state");

        assert_eq!(load_default_venue(None, &venues_dir, &state_dir), Ok(None));
        assert!(!state_dir.join(LAST_VENUE_FILE).exists(), "nothing may be persisted");
        assert_eq!(load_persisted_venue(&state_dir), None);

        let _ = fs::remove_dir_all(&venues_dir);
        let _ = fs::remove_dir_all(&state_dir);
    }

    // F-465 test (2): default set to a valid venue -> loads and persists.
    #[test]
    fn load_default_venue_set_loads_and_persists() {
        let venues_dir = test_venues_dir("f465_t2_venues", "f465-venue");
        let state_dir = fresh_dir("f465_t2_state");

        let name = load_default_venue(Some("f465-venue"), &venues_dir, &state_dir).unwrap();
        assert_eq!(name, Some("f465-venue".to_string()));
        assert_eq!(load_persisted_venue(&state_dir), Some("f465-venue".to_string()));

        let _ = fs::remove_dir_all(&venues_dir);
        let _ = fs::remove_dir_all(&state_dir);
    }

    // F-465 test (3): default set to an unknown name -> error, nothing persisted.
    #[test]
    fn load_default_venue_unknown_errors_without_persist() {
        let venues_dir = test_venues_dir("f465_t3_venues", "f465-venue");
        let state_dir = fresh_dir("f465_t3_state");

        let err = load_default_venue(Some("no-such-venue"), &venues_dir, &state_dir).unwrap_err();
        assert!(err.contains("venue not found"), "Error: {}", err);
        assert!(!state_dir.join(LAST_VENUE_FILE).exists(), "nothing may be persisted");

        let _ = fs::remove_dir_all(&venues_dir);
        let _ = fs::remove_dir_all(&state_dir);
    }

    #[test]
    fn load_default_venue_nonexistent_venue_dir() {
        let state_dir = fresh_dir("us113_nodir_test");

        let err = load_default_venue(
            Some("f465-venue"),
            Path::new("/tmp/us113_nonexistent_venues_xyz"),
            &state_dir,
        )
        .unwrap_err();
        assert!(
            err.contains("venue not found") || err.contains("cannot read"),
            "Error: {}",
            err,
        );
        assert!(!state_dir.join(LAST_VENUE_FILE).exists(), "nothing may be persisted");

        let _ = fs::remove_dir_all(&state_dir);
    }

    // F-465 test (5): persisted valid venue, default unset -> restored,
    // gate closed, gains pending.
    #[test]
    fn startup_restores_persisted_venue_gate_closed() {
        let venues_dir = test_venues_dir("f465_t5_venues", "f465-venue");
        let state_dir = fresh_dir("f465_t5_state");
        persist_venue_name("f465-venue", &state_dir);

        let s = resolve_startup_venue(&venues_dir, &state_dir, None);
        assert_eq!(s.active_venue, Some("f465-venue".to_string()));
        assert!(!s.gate_open, "D-063: gate closed at startup");
        assert_eq!(s.pending_gains.len(), 8);
        for (_, mult) in &s.pending_gains {
            assert!((mult - 0.1).abs() < 1e-9, "-20 dB pending, got {}", mult);
        }

        let _ = fs::remove_dir_all(&venues_dir);
        let _ = fs::remove_dir_all(&state_dir);
    }

    // F-465 tests (6) + (7): persisted unknown name, default unset -> no
    // fallback to any venue, get_venue reads none, open_gate is refused,
    // and the persisted file is left unchanged.
    #[test]
    fn startup_unknown_persisted_venue_is_none_and_gate_refused() {
        let venues_dir = test_venues_dir("f465_t6_venues", "f465-venue");
        let state_dir = fresh_dir("f465_t6_state");
        persist_venue_name("gone-venue", &state_dir);
        let before = fs::read(state_dir.join(LAST_VENUE_FILE)).unwrap();

        let s = resolve_startup_venue(&venues_dir, &state_dir, None);
        assert_eq!(s.active_venue, None, "get_venue must report no venue");
        assert!(s.pending_gains.is_empty());
        assert!(!s.gate_open);
        assert_eq!(
            open_gate_precheck(&s.pending_gains, s.gate_open),
            Err("no venue loaded".to_string()),
        );
        assert_eq!(fs::read(state_dir.join(LAST_VENUE_FILE)).unwrap(), before);

        let _ = fs::remove_dir_all(&venues_dir);
        let _ = fs::remove_dir_all(&state_dir);
    }

    // Upgrade path (team-lead, WS-A): the persisted last-venue AND its .bak
    // name venues the new build no longer ships. GM starts with no venue,
    // gate closed, nothing pending, and leaves both files as they were (the
    // WARN is logged by resolve_startup_venue; it is not an error).
    #[test]
    fn startup_persisted_and_backup_venues_no_longer_shipped() {
        let venues_dir = test_venues_dir("ws_a_upgrade_venues", "f465-venue");
        let state_dir = fresh_dir("ws_a_upgrade_state");
        persist_venue_name("old-gone-venue", &state_dir);
        persist_venue_name("gone-venue", &state_dir);
        let bak = state_dir.join(format!("{}.bak", LAST_VENUE_FILE));
        assert!(bak.exists(), "second persist leaves a .bak");
        let before = fs::read(state_dir.join(LAST_VENUE_FILE)).unwrap();
        let before_bak = fs::read(&bak).unwrap();

        let s = resolve_startup_venue(&venues_dir, &state_dir, None);
        assert_eq!(s, StartupVenue { active_venue: None, pending_gains: Vec::new(), gate_open: false });

        // Primary gone too: the .bak's unshipped venue is not used either.
        fs::remove_file(state_dir.join(LAST_VENUE_FILE)).unwrap();
        let s2 = resolve_startup_venue(&venues_dir, &state_dir, None);
        assert_eq!(s2.active_venue, None);
        assert!(!s2.gate_open);
        assert_eq!(fs::read(&bak).unwrap(), before_bak, "the .bak is left as it was");
        let _ = before;

        let _ = fs::remove_dir_all(&venues_dir);
        let _ = fs::remove_dir_all(&state_dir);
    }

    #[test]
    fn startup_first_boot_default_unset_is_none() {
        let venues_dir = test_venues_dir("f465_t1b_venues", "f465-venue");
        let state_dir = fresh_dir("f465_t1b_state");

        let s = resolve_startup_venue(&venues_dir, &state_dir, None);
        assert_eq!(s, StartupVenue { active_venue: None, pending_gains: Vec::new(), gate_open: false });
        assert!(!state_dir.join(LAST_VENUE_FILE).exists());

        let _ = fs::remove_dir_all(&venues_dir);
        let _ = fs::remove_dir_all(&state_dir);
    }

    #[test]
    fn open_gate_precheck_states() {
        let gains = vec![("gain_left_hp".to_string(), 0.1)];
        assert_eq!(open_gate_precheck(&gains, false), Ok(()));
        assert_eq!(open_gate_precheck(&gains, true), Err("gate already open".to_string()));
        assert_eq!(open_gate_precheck(&[], false), Err("no venue loaded".to_string()));
    }

    // F-465 test (4): no built-in default venue name in the non-test code.
    // Comment lines are skipped; everything after `#[cfg(test)]` is tests.
    #[test]
    fn no_builtin_default_venue_in_source() {
        for (file, src) in [("venue.rs", include_str!("venue.rs")), ("main.rs", include_str!("main.rs"))] {
            let code = src.split("#[cfg(test)]").next().unwrap();
            for (i, line) in code.lines().enumerate() {
                if line.trim_start().starts_with("//") {
                    continue;
                }
                assert!(
                    !line.contains("foh-passthrough"),
                    "{}:{}: built-in default venue name: {}", file, i + 1, line,
                );
            }
        }
    }

    // -----------------------------------------------------------------------
    // FOH passthrough venue config (US-113)
    // -----------------------------------------------------------------------

    #[test]
    fn foh_passthrough_venue_parses_and_validates() {
        let venues_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .parent()
            .unwrap()
            .join("configs/venues");

        if !venues_dir.exists() {
            return;
        }

        let profile = find_venue(&venues_dir, "foh-passthrough").unwrap();
        assert_eq!(profile.name, "foh-passthrough");
        assert_eq!(profile.channels.len(), 8);

        // Verify all 8 channels exist.
        for ch in CHANNEL_NAMES {
            assert!(
                profile.channels.contains_key(*ch),
                "Missing channel: {}",
                ch,
            );
        }
    }

    #[test]
    fn foh_passthrough_unity_gains() {
        let venues_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .parent()
            .unwrap()
            .join("configs/venues");

        if !venues_dir.exists() {
            return;
        }

        let profile = find_venue(&venues_dir, "foh-passthrough").unwrap();
        let gains = venue_gains(&profile);
        assert_eq!(gains.len(), 8);

        // All channels should be unity gain (0 dB = Mult 1.0).
        for (param_name, mult) in &gains {
            assert!(
                (*mult - 1.0).abs() < 1e-10,
                "Expected unity gain for {}, got {}",
                param_name,
                mult,
            );
        }
    }

    #[test]
    fn foh_passthrough_all_dirac_coefficients() {
        let venues_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .parent()
            .unwrap()
            .join("configs/venues");

        if !venues_dir.exists() {
            return;
        }

        let profile = find_venue(&venues_dir, "foh-passthrough").unwrap();
        for (ch_name, ch_config) in &profile.channels {
            assert_eq!(
                ch_config.coefficients, "dirac.wav",
                "Channel {} should use dirac.wav, got {}",
                ch_name, ch_config.coefficients,
            );
        }
    }

    #[test]
    fn foh_passthrough_zero_delay() {
        let venues_dir = PathBuf::from(env!("CARGO_MANIFEST_DIR"))
            .parent()
            .unwrap()
            .parent()
            .unwrap()
            .join("configs/venues");

        if !venues_dir.exists() {
            return;
        }

        let profile = find_venue(&venues_dir, "foh-passthrough").unwrap();
        for (ch_name, ch_config) in &profile.channels {
            assert!(
                ch_config.delay_ms.abs() < 1e-10,
                "Channel {} should have zero delay, got {}",
                ch_name, ch_config.delay_ms,
            );
        }
    }
}
