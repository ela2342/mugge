//! F-636 (c2a): the one-client capture's non-PipeWire parts (design r2,
//! a1b73345; Arch 93c3f248, AE 2dcc640b).
//!
//! In the same process cycle as the excitation, the RT thread copies one
//! frame [mic, ref0, ref1, ref2, ref3] per sample into a lock-free
//! single-producer / single-consumer ring. No allocation, no lock, no
//! syscall on the RT side; a full ring drops the frame and counts it (the
//! session then rejects that measurement). A non-RT thread drains the ring
//! into a 5-channel float32 WAV under --measurement-file-root.
//!
//! Not wired into the PipeWire filter yet (c2b) nor the `measure` RPC
//! (c2c).
#![allow(dead_code)]

use std::cell::UnsafeCell;
use std::io::{Seek, SeekFrom, Write};
use std::sync::atomic::{AtomicBool, AtomicU64, AtomicUsize, Ordering};

/// Channels per captured frame: the mic, then the 4 speaker references
/// (pi4audio-convolver-out AUX0..3, after the FIR).
pub const CAPTURE_CHANNELS: usize = 5;

/// The capture stream's node name (GM links its input_AUX0..4 ports).
pub const CAPTURE_NODE_NAME: &str = "pi4audio-signal-gen-capture";

/// Ring capacity: 10 s at 48 kHz (the writer thread drains it during a
/// measure; ~1 MB per second of capture).
pub const RING_FRAMES: usize = 48_000 * 10;

/// The capture ring, set once at startup when the capture stream exists;
/// the `measure` RPC (non-RT) arms, drains and disarms it.
pub static CAPTURE_RING: std::sync::OnceLock<std::sync::Arc<CaptureRing>> =
    std::sync::OnceLock::new();

/// RT side: push interleaved 5-channel samples (a whole number of frames)
/// into the ring; a partial trailing frame is ignored. No allocation.
#[inline]
pub fn push_interleaved(ring: &CaptureRing, samples: &[f32]) {
    for f in samples.chunks_exact(CAPTURE_CHANNELS) {
        ring.push_frame(&[f[0], f[1], f[2], f[3], f[4]]);
    }
}

/// A lock-free SPSC ring of capture frames. `push_frame` is RT-safe (one
/// producer: the process callback); `pop_into` runs on one non-RT thread.
pub struct CaptureRing {
    buf: Box<[UnsafeCell<f32>]>,
    frames: usize,
    head: AtomicUsize, // next frame to write (producer)
    tail: AtomicUsize, // next frame to read (consumer)
    dropped: AtomicU64,
    armed: AtomicBool,
}

// SAFETY: one producer writes only slots between tail and head (exclusive
// of the consumer's region), published with Release; one consumer reads only
// slots it observed published with Acquire. The cells are never aliased
// mutably across threads.
unsafe impl Sync for CaptureRing {}
unsafe impl Send for CaptureRing {}

impl CaptureRing {
    /// A ring holding `frames` frames (allocated here, on the non-RT side).
    pub fn new(frames: usize) -> Self {
        let frames = frames.max(2);
        let buf = (0..frames * CAPTURE_CHANNELS)
            .map(|_| UnsafeCell::new(0.0f32))
            .collect::<Vec<_>>()
            .into_boxed_slice();
        Self {
            buf,
            frames,
            head: AtomicUsize::new(0),
            tail: AtomicUsize::new(0),
            dropped: AtomicU64::new(0),
            armed: AtomicBool::new(false),
        }
    }

    /// Start a capture: empty the ring, clear the drop count, then arm.
    /// Call only while the producer is not pushing (it checks `armed`).
    pub fn arm(&self) {
        self.armed.store(false, Ordering::SeqCst);
        let h = self.head.load(Ordering::Acquire);
        self.tail.store(h, Ordering::Release);
        self.dropped.store(0, Ordering::Relaxed);
        self.armed.store(true, Ordering::SeqCst);
    }

    /// Stop capturing; already-pushed frames can still be drained.
    pub fn disarm(&self) {
        self.armed.store(false, Ordering::SeqCst);
    }

    pub fn is_armed(&self) -> bool {
        self.armed.load(Ordering::Acquire)
    }

    /// Frames dropped because the ring was full (any > 0 voids a measure).
    pub fn dropped(&self) -> u64 {
        self.dropped.load(Ordering::Relaxed)
    }

    /// RT side: append one frame if armed. Never blocks or allocates.
    /// Returns false when not armed or when the frame was dropped.
    #[inline]
    pub fn push_frame(&self, frame: &[f32; CAPTURE_CHANNELS]) -> bool {
        if !self.armed.load(Ordering::Acquire) {
            return false;
        }
        let head = self.head.load(Ordering::Relaxed);
        let tail = self.tail.load(Ordering::Acquire);
        let next = (head + 1) % self.frames;
        if next == tail {
            self.dropped.fetch_add(1, Ordering::Relaxed);
            return false;
        }
        let base = head * CAPTURE_CHANNELS;
        for (i, x) in frame.iter().enumerate() {
            // SAFETY: slot `head` is outside the consumer's readable range
            // (tail..head) until head is published below.
            unsafe { *self.buf[base + i].get() = *x };
        }
        self.head.store(next, Ordering::Release);
        true
    }

    /// Non-RT side: move every published frame into `out` (interleaved).
    /// Returns the number of frames moved.
    pub fn pop_into(&self, out: &mut Vec<f32>) -> usize {
        let head = self.head.load(Ordering::Acquire);
        let mut tail = self.tail.load(Ordering::Relaxed);
        let mut n = 0;
        while tail != head {
            let base = tail * CAPTURE_CHANNELS;
            for i in 0..CAPTURE_CHANNELS {
                // SAFETY: slots tail..head were published by the producer.
                out.push(unsafe { *self.buf[base + i].get() });
            }
            tail = (tail + 1) % self.frames;
            n += 1;
        }
        self.tail.store(tail, Ordering::Release);
        n
    }
}

/// A 5-channel IEEE-float WAV, written incrementally; `finish` patches the
/// RIFF and data sizes.
pub struct WavWriter<W: Write + Seek> {
    out: W,
    data_bytes: u64,
    sample_rate: u32,
}

impl<W: Write + Seek> WavWriter<W> {
    pub fn new(mut out: W, sample_rate: u32) -> std::io::Result<Self> {
        let ch = CAPTURE_CHANNELS as u16;
        let mut h = Vec::with_capacity(44);
        h.extend_from_slice(b"RIFF");
        h.extend_from_slice(&0u32.to_le_bytes()); // patched in finish()
        h.extend_from_slice(b"WAVEfmt ");
        h.extend_from_slice(&16u32.to_le_bytes());
        h.extend_from_slice(&3u16.to_le_bytes()); // IEEE float
        h.extend_from_slice(&ch.to_le_bytes());
        h.extend_from_slice(&sample_rate.to_le_bytes());
        h.extend_from_slice(&(sample_rate * 4 * ch as u32).to_le_bytes());
        h.extend_from_slice(&(4 * ch).to_le_bytes());
        h.extend_from_slice(&32u16.to_le_bytes());
        h.extend_from_slice(b"data");
        h.extend_from_slice(&0u32.to_le_bytes()); // patched in finish()
        out.write_all(&h)?;
        Ok(Self { out, data_bytes: 0, sample_rate })
    }

    /// Append interleaved frames (a multiple of CAPTURE_CHANNELS samples).
    pub fn write_interleaved(&mut self, samples: &[f32]) -> std::io::Result<()> {
        if samples.len() % CAPTURE_CHANNELS != 0 {
            return Err(std::io::Error::new(std::io::ErrorKind::InvalidInput,
                "not a whole number of capture frames"));
        }
        let mut bytes = Vec::with_capacity(samples.len() * 4);
        for s in samples {
            bytes.extend_from_slice(&s.to_le_bytes());
        }
        self.out.write_all(&bytes)?;
        self.data_bytes += bytes.len() as u64;
        Ok(())
    }

    pub fn frames(&self) -> u64 {
        self.data_bytes / (4 * CAPTURE_CHANNELS as u64)
    }

    /// Patch the sizes and flush; returns the writer.
    pub fn finish(mut self) -> std::io::Result<W> {
        let data = u32::try_from(self.data_bytes).map_err(|_| {
            std::io::Error::new(std::io::ErrorKind::InvalidData, "capture too long for a WAV")
        })?;
        self.out.seek(SeekFrom::Start(4))?;
        self.out.write_all(&(36 + data).to_le_bytes())?;
        self.out.seek(SeekFrom::Start(40))?;
        self.out.write_all(&data.to_le_bytes())?;
        self.out.seek(SeekFrom::End(0))?;
        self.out.flush()?;
        let _ = self.sample_rate;
        Ok(self.out)
    }
}

#[cfg(test)]
mod tests {
    use super::*;
    use std::io::Cursor;

    fn frame(i: usize) -> [f32; CAPTURE_CHANNELS] {
        [i as f32, i as f32 + 0.1, i as f32 + 0.2, i as f32 + 0.3, i as f32 + 0.4]
    }

    #[test]
    fn push_interleaved_keeps_mic_and_refs_of_one_cycle_together() {
        // One capture buffer = 3 frames of [mic, ref0..ref3], as PipeWire
        // delivers them for one cycle, plus a stray partial frame.
        let r = CaptureRing::new(16);
        r.arm();
        let mut buf = Vec::new();
        for i in 0..3 {
            buf.extend_from_slice(&frame(i));
        }
        buf.extend_from_slice(&[9.0, 9.0]);
        push_interleaved(&r, &buf);
        let mut out = Vec::new();
        assert_eq!(r.pop_into(&mut out), 3);
        assert_eq!(out, buf[..15].to_vec());
    }

    #[test]
    fn unarmed_ring_takes_nothing() {
        let r = CaptureRing::new(8);
        assert!(!r.push_frame(&frame(1)));
        let mut out = Vec::new();
        assert_eq!(r.pop_into(&mut out), 0);
        assert_eq!(r.dropped(), 0);
    }

    #[test]
    fn frames_come_out_in_order_across_wraparound() {
        let r = CaptureRing::new(4); // holds 3 frames at a time
        r.arm();
        let mut out = Vec::new();
        let mut next = 0;
        for round in 0..10 {
            for _ in 0..3 {
                assert!(r.push_frame(&frame(next)), "round {}", round);
                next += 1;
            }
            assert_eq!(r.pop_into(&mut out), 3);
        }
        assert_eq!(out.len(), 30 * CAPTURE_CHANNELS);
        for i in 0..30 {
            assert_eq!(&out[i * CAPTURE_CHANNELS..(i + 1) * CAPTURE_CHANNELS], &frame(i)[..]);
        }
        assert_eq!(r.dropped(), 0);
    }

    #[test]
    fn a_full_ring_drops_and_counts_without_blocking() {
        let r = CaptureRing::new(4);
        r.arm();
        for i in 0..3 {
            assert!(r.push_frame(&frame(i)));
        }
        assert!(!r.push_frame(&frame(99)));
        assert!(!r.push_frame(&frame(100)));
        assert_eq!(r.dropped(), 2);
        let mut out = Vec::new();
        assert_eq!(r.pop_into(&mut out), 3);
        assert_eq!(&out[..CAPTURE_CHANNELS], &frame(0)[..]);
    }

    #[test]
    fn arm_resets_the_ring_and_the_drop_count() {
        let r = CaptureRing::new(4);
        r.arm();
        for i in 0..5 {
            r.push_frame(&frame(i));
        }
        assert!(r.dropped() > 0);
        r.arm();
        assert_eq!(r.dropped(), 0);
        let mut out = Vec::new();
        assert_eq!(r.pop_into(&mut out), 0);
        r.disarm();
        assert!(!r.push_frame(&frame(7)));
    }

    #[test]
    fn producer_and_consumer_threads_keep_every_frame_in_order() {
        let r = std::sync::Arc::new(CaptureRing::new(1024));
        r.arm();
        let p = std::sync::Arc::clone(&r);
        const N: usize = 50_000;
        let t = std::thread::spawn(move || {
            let mut i = 0;
            while i < N {
                if p.push_frame(&frame(i)) {
                    i += 1;
                } else {
                    std::thread::yield_now();
                }
            }
        });
        let mut out = Vec::new();
        while out.len() < N * CAPTURE_CHANNELS {
            r.pop_into(&mut out);
            std::thread::yield_now();
        }
        t.join().unwrap();
        for i in 0..N {
            assert_eq!(out[i * CAPTURE_CHANNELS], i as f32, "frame {}", i);
        }
    }

    #[test]
    fn wav_writer_produces_a_valid_5ch_float_file() {
        let mut w = WavWriter::new(Cursor::new(Vec::new()), 48000).unwrap();
        let mut samples = Vec::new();
        for i in 0..7 {
            samples.extend_from_slice(&frame(i));
        }
        w.write_interleaved(&samples).unwrap();
        assert!(w.write_interleaved(&[1.0, 2.0]).is_err());
        assert_eq!(w.frames(), 7);
        let bytes = w.finish().unwrap().into_inner();
        assert_eq!(&bytes[0..4], b"RIFF");
        assert_eq!(u32::from_le_bytes(bytes[4..8].try_into().unwrap()) as usize, bytes.len() - 8);
        assert_eq!(&bytes[8..16], b"WAVEfmt ");
        assert_eq!(u16::from_le_bytes([bytes[20], bytes[21]]), 3);
        assert_eq!(u16::from_le_bytes([bytes[22], bytes[23]]), 5);
        assert_eq!(u32::from_le_bytes(bytes[24..28].try_into().unwrap()), 48000);
        assert_eq!(&bytes[36..40], b"data");
        let data = u32::from_le_bytes(bytes[40..44].try_into().unwrap()) as usize;
        assert_eq!(data, 7 * 5 * 4);
        let first: Vec<f32> = bytes[44..44 + 20]
            .chunks(4)
            .map(|c| f32::from_le_bytes(c.try_into().unwrap()))
            .collect();
        assert_eq!(first, frame(0).to_vec());
    }
}
