//! Run a child process with a deadline (F-590, Architect: deadline + kill +
//! reap, no thread, no crate; stdout to a FILE).
//!
//! GM's PipeWire main loop must never wait unbounded on a child: a wedged
//! `pw-dump` used to freeze RPC handling, Close Gate included. pw-dump writes
//! ~450 KB, far over a 64 KB pipe buffer, so its stdout goes to a temporary
//! file (never a pipe nobody reads while polling): the caller polls
//! `try_wait` until the deadline, kills and reaps the child on expiry, and
//! reads the file only after the child exited. The file is unlinked in every
//! case. The GM unit sets CPUSchedulingResetOnFork, so the child runs
//! SCHED_OTHER (F-549; AE F-590 must (b)).

use std::fs::File;
use std::io::Read;
use std::path::{Path, PathBuf};
use std::process::{Command, Stdio};
use std::sync::atomic::{AtomicU64, Ordering};
use std::time::{Duration, Instant};

const POLL: Duration = Duration::from_millis(10);
static SEQ: AtomicU64 = AtomicU64::new(0);

/// Removes the output file when dropped.
struct TempOut(PathBuf);

impl Drop for TempOut {
    fn drop(&mut self) {
        let _ = std::fs::remove_file(&self.0);
    }
}

fn temp_dir() -> PathBuf {
    std::env::var_os("XDG_RUNTIME_DIR")
        .map(PathBuf::from)
        .filter(|p| p.is_dir())
        .unwrap_or_else(std::env::temp_dir)
}

/// How many names `create_out` tries before it gives up.
const CREATE_TRIES: u32 = 64;

/// Create a NEW output file `.gm-<program>-<pid>-<seq>.out` under `dir`.
/// create_new = O_EXCL (Arch N1): never reuse or follow an existing path. A
/// name that exists (e.g. left behind by a killed process with a reused
/// pid) is skipped and left untouched; the next sequence number is tried.
fn create_out(dir: &Path, program: &str, mut next_seq: impl FnMut() -> u64)
    -> Result<(PathBuf, File), String>
{
    let stem = program.rsplit('/').next().unwrap_or("child");
    let mut last = String::new();
    for _ in 0..CREATE_TRIES {
        let path = dir.join(format!(".gm-{}-{}-{}.out", stem, std::process::id(), next_seq()));
        match std::fs::OpenOptions::new().write(true).create_new(true).open(&path) {
            Ok(f) => return Ok((path, f)),
            Err(e) if e.kind() == std::io::ErrorKind::AlreadyExists => {
                last = format!("{} exists", path.display());
            }
            Err(e) => return Err(format!("{}: temp file {}: {}", program, path.display(), e)),
        }
    }
    Err(format!("{}: no free temp file name in {} ({})", program, dir.display(), last))
}

/// Run `program args...` with its stdout in a temp file under `dir`; return
/// the stdout, or an error: not startable, "<program> timeout" (killed and
/// reaped at `timeout`), or a non-zero exit.
pub fn output_with_timeout_in(dir: &Path, program: &str, args: &[&str], timeout: Duration)
    -> Result<Vec<u8>, String>
{
    let (path, file) = create_out(dir, program, || SEQ.fetch_add(1, Ordering::Relaxed))?;
    let _guard = TempOut(path.clone());
    let mut child = Command::new(program)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::from(file))
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("{} failed to execute: {}", program, e))?;
    let deadline = Instant::now() + timeout;
    let status = loop {
        match child.try_wait() {
            Ok(Some(s)) => break s,
            Ok(None) if Instant::now() >= deadline => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(format!("{} timeout", program));
            }
            Ok(None) => std::thread::sleep(POLL),
            Err(e) => {
                let _ = child.kill();
                let _ = child.wait();
                return Err(format!("{} wait failed: {}", program, e));
            }
        }
    };
    if !status.success() {
        return Err(format!("{} exited {}", program, status));
    }
    let mut out = Vec::new();
    File::open(&path)
        .and_then(|mut f| f.read_to_end(&mut out))
        .map_err(|e| format!("{}: reading its output: {}", program, e))?;
    Ok(out)
}

/// As [`output_with_timeout_in`], in `$XDG_RUNTIME_DIR` (else the temp dir).
pub fn output_with_timeout(program: &str, args: &[&str], timeout: Duration) -> Result<Vec<u8>, String> {
    output_with_timeout_in(&temp_dir(), program, args, timeout)
}

#[cfg(test)]
mod tests {
    use super::*;

    fn dir() -> PathBuf {
        let d = std::env::temp_dir().join(format!("gm-subproc-{}-{}", std::process::id(),
            SEQ.fetch_add(1, Ordering::Relaxed)));
        std::fs::create_dir_all(&d).unwrap();
        d
    }

    fn leftovers(d: &Path) -> usize {
        std::fs::read_dir(d).unwrap().count()
    }

    #[test]
    fn returns_stdout_and_removes_the_file() {
        let d = dir();
        let out = output_with_timeout_in(&d, "sh", &["-c", "printf hello"], Duration::from_secs(5)).unwrap();
        assert_eq!(out, b"hello");
        assert_eq!(leftovers(&d), 0);
    }

    #[test]
    fn fake_pw_dump_over_64k_does_not_stall() {
        // Like pw-dump (~450 KB): far over a pipe buffer, must finish fast.
        let d = dir();
        let t = Instant::now();
        let out = output_with_timeout_in(&d, "sh", &["-c", "head -c 500000 /dev/zero"],
            Duration::from_secs(2)).unwrap();
        assert_eq!(out.len(), 500_000);
        assert!(t.elapsed() < Duration::from_secs(1), "{:?}", t.elapsed());
        assert_eq!(leftovers(&d), 0);
    }

    #[test]
    fn wedged_child_is_killed_and_reaped_at_the_deadline() {
        let d = dir();
        let t = Instant::now();
        let e = output_with_timeout_in(&d, "sh", &["-c", "exec sleep 30"], Duration::from_millis(200)).unwrap_err();
        assert_eq!(e, "sh timeout");
        assert!(t.elapsed() < Duration::from_secs(2), "{:?}", t.elapsed());
        assert_eq!(leftovers(&d), 0);
    }

    #[test]
    fn leftover_temp_file_is_skipped_and_untouched() {
        // A file with the next name already exists (a killed GM's leftover,
        // or a planted path): O_EXCL refuses it, the next name is used, and
        // the leftover keeps its content (never truncated or followed).
        let d = dir();
        let name = |seq: u64| d.join(format!(".gm-sh-{}-{}.out", std::process::id(), seq));
        std::fs::write(name(0), b"left behind").unwrap();
        std::fs::write(name(1), b"left behind").unwrap();
        let mut seq = 0u64;
        let (path, _f) = create_out(&d, "sh", || { seq += 1; seq - 1 }).unwrap();
        assert_eq!(path, name(2));
        assert_eq!(std::fs::read(name(0)).unwrap(), b"left behind");
        assert_eq!(std::fs::read(name(1)).unwrap(), b"left behind");
    }

    #[test]
    fn every_name_taken_is_an_error_not_a_hang() {
        let d = dir();
        for seq in 0..u64::from(CREATE_TRIES) {
            std::fs::write(d.join(format!(".gm-sh-{}-{}.out", std::process::id(), seq)), b"x").unwrap();
        }
        let mut seq = 0u64;
        let e = create_out(&d, "sh", || { seq += 1; seq - 1 }).unwrap_err();
        assert!(e.contains("no free temp file name"), "{}", e);
    }

    #[test]
    fn a_leftover_in_the_dir_does_not_break_a_run() {
        let d = dir();
        std::fs::write(d.join(".gm-sh-1-0.out"), b"old").unwrap();
        let out = output_with_timeout_in(&d, "sh", &["-c", "printf ok"], Duration::from_secs(5)).unwrap();
        assert_eq!(out, b"ok");
        assert_eq!(leftovers(&d), 1); // only the old file; ours was removed
    }

    #[test]
    fn nonzero_exit_and_missing_program_are_errors() {
        let d = dir();
        let e = output_with_timeout_in(&d, "sh", &["-c", "exit 3"], Duration::from_secs(5)).unwrap_err();
        assert!(e.starts_with("sh exited"), "{}", e);
        let e = output_with_timeout_in(&d, "/nonexistent/pw-dump", &[], Duration::from_secs(1)).unwrap_err();
        assert!(e.contains("failed to execute"), "{}", e);
        assert_eq!(leftovers(&d), 0);
    }
}
