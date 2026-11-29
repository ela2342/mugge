//! Run a child process with a deadline (F-590).
//!
//! GM's PipeWire main loop must never wait unbounded on a child: a wedged
//! `pw-dump` used to freeze RPC handling, Close Gate included. The child's
//! stdout is drained on a helper thread (a full pipe would otherwise stall
//! the child until the deadline); the caller polls `try_wait` until the
//! deadline, then kills and reaps the child.

use std::io::Read;
use std::process::{Command, Stdio};
use std::time::{Duration, Instant};

const POLL: Duration = Duration::from_millis(10);

/// Run `program args...`, return its stdout, or an error string: not
/// startable, killed at `timeout` ("timed out after N ms"), or a non-zero
/// exit.
pub fn output_with_timeout(program: &str, args: &[&str], timeout: Duration) -> Result<Vec<u8>, String> {
    let mut child = Command::new(program)
        .args(args)
        .stdin(Stdio::null())
        .stdout(Stdio::piped())
        .stderr(Stdio::null())
        .spawn()
        .map_err(|e| format!("{} failed to execute: {}", program, e))?;
    let mut stdout = child.stdout.take().expect("piped stdout");
    let reader = std::thread::spawn(move || {
        let mut buf = Vec::new();
        let _ = stdout.read_to_end(&mut buf);
        buf
    });
    let deadline = Instant::now() + timeout;
    let status = loop {
        match child.try_wait() {
            Ok(Some(s)) => break s,
            Ok(None) if Instant::now() >= deadline => {
                let _ = child.kill();
                let _ = child.wait();
                // Never join here: a grandchild could still hold the pipe.
                // The detached reader ends when the pipe closes.
                drop(reader);
                return Err(format!("{} timed out after {} ms", program, timeout.as_millis()));
            }
            Ok(None) => std::thread::sleep(POLL),
            Err(e) => {
                let _ = child.kill();
                let _ = child.wait();
                drop(reader);
                return Err(format!("{} wait failed: {}", program, e));
            }
        }
    };
    let out = reader.join().map_err(|_| format!("{} output reader panicked", program))?;
    if !status.success() {
        return Err(format!("{} exited {}", program, status));
    }
    Ok(out)
}

#[cfg(test)]
mod tests {
    use super::*;

    #[test]
    fn returns_stdout() {
        let out = output_with_timeout("sh", &["-c", "printf hello"], Duration::from_secs(5)).unwrap();
        assert_eq!(out, b"hello");
    }

    #[test]
    fn large_output_does_not_stall() {
        // ~1 MB, far above a pipe buffer: must finish well before the deadline.
        let t = Instant::now();
        let out = output_with_timeout("sh", &["-c", "head -c 1000000 /dev/zero"], Duration::from_secs(5)).unwrap();
        assert_eq!(out.len(), 1_000_000);
        assert!(t.elapsed() < Duration::from_secs(4));
    }

    #[test]
    fn wedged_child_is_killed_at_the_deadline() {
        let t = Instant::now();
        let e = output_with_timeout("sh", &["-c", "exec sleep 30"], Duration::from_millis(200)).unwrap_err();
        assert_eq!(e, "sh timed out after 200 ms");
        assert!(t.elapsed() < Duration::from_secs(3), "{:?}", t.elapsed());
    }

    #[test]
    fn grandchild_holding_the_pipe_does_not_block_the_caller() {
        let t = Instant::now();
        let e = output_with_timeout("sh", &["-c", "sleep 30; true"], Duration::from_millis(200)).unwrap_err();
        assert!(e.contains("timed out"), "{}", e);
        assert!(t.elapsed() < Duration::from_secs(3), "{:?}", t.elapsed());
    }

    #[test]
    fn nonzero_exit_and_missing_program_are_errors() {
        let e = output_with_timeout("sh", &["-c", "exit 3"], Duration::from_secs(5)).unwrap_err();
        assert!(e.starts_with("sh exited"), "{}", e);
        let e = output_with_timeout("/nonexistent/pw-dump", &[], Duration::from_secs(1)).unwrap_err();
        assert!(e.contains("failed to execute"), "{}", e);
    }
}
