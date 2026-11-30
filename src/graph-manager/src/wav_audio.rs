//! F-628: "the same audio" for two WAV files, sample-exact, not byte-exact.
//!
//! A filter WAV published twice from the same samples differs in bytes:
//! libsndfile writes a PEAK chunk with a timestamp. Two files hold the same
//! audio when their `fmt ` fields are equal (format tag, channels, sample
//! rate, bits per sample, block align; for WAVE_FORMAT_EXTENSIBLE also the
//! valid bits and the sub-format GUID) and their `data` chunks are
//! byte-equal, i.e. the same frames and samples. Every other chunk (PEAK,
//! LIST, fact, ...) is ignored. Anything malformed (no RIFF/WAVE header, a
//! missing or repeated `fmt `/`data`, a truncated chunk) is an error, and
//! the caller treats an error as "different" (AE: any doubt -> restart).

use std::path::Path;

/// The `fmt ` fields that decide how the samples are read.
#[derive(Debug, Clone, PartialEq, Eq)]
pub struct Format {
    pub format_tag: u16,
    pub channels: u16,
    pub sample_rate: u32,
    pub bits_per_sample: u16,
    pub block_align: u16,
    /// WAVE_FORMAT_EXTENSIBLE only: valid bits + the 16-byte sub-format GUID.
    pub extensible: Option<(u16, [u8; 16])>,
}

const WAVE_FORMAT_EXTENSIBLE: u16 = 0xFFFE;

/// The format and the raw `data` bytes of a WAV image.
pub fn parse(bytes: &[u8]) -> Result<(Format, &[u8]), String> {
    if bytes.len() < 12 || &bytes[0..4] != b"RIFF" || &bytes[8..12] != b"WAVE" {
        return Err("not a RIFF/WAVE file".to_string());
    }
    let mut pos = 12usize;
    let mut fmt: Option<Format> = None;
    let mut data: Option<&[u8]> = None;
    while pos < bytes.len() {
        if bytes.len() - pos < 8 {
            return Err(format!("truncated chunk header at {}", pos));
        }
        let id = &bytes[pos..pos + 4];
        let size = u32::from_le_bytes(bytes[pos + 4..pos + 8].try_into().unwrap()) as usize;
        let body_start = pos + 8;
        let body_end = body_start
            .checked_add(size)
            .filter(|e| *e <= bytes.len())
            .ok_or_else(|| format!("chunk {:?} runs past the end", String::from_utf8_lossy(id)))?;
        let body = &bytes[body_start..body_end];
        match id {
            b"fmt " => {
                if fmt.is_some() {
                    return Err("two fmt chunks".to_string());
                }
                fmt = Some(parse_fmt(body)?);
            }
            b"data" => {
                if data.is_some() {
                    return Err("two data chunks".to_string());
                }
                data = Some(body);
            }
            _ => {}
        }
        // Chunks are padded to an even size.
        pos = body_end + (size & 1);
    }
    let fmt = fmt.ok_or("no fmt chunk")?;
    let data = data.ok_or("no data chunk")?;
    if fmt.block_align == 0 || data.len() % fmt.block_align as usize != 0 {
        return Err("data is not a whole number of frames".to_string());
    }
    Ok((fmt, data))
}

fn parse_fmt(b: &[u8]) -> Result<Format, String> {
    if b.len() < 16 {
        return Err("fmt chunk too short".to_string());
    }
    let u16_at = |i: usize| u16::from_le_bytes([b[i], b[i + 1]]);
    let format_tag = u16_at(0);
    let extensible = if format_tag == WAVE_FORMAT_EXTENSIBLE {
        if b.len() < 40 {
            return Err("extensible fmt chunk too short".to_string());
        }
        let mut guid = [0u8; 16];
        guid.copy_from_slice(&b[24..40]);
        Some((u16_at(18), guid))
    } else {
        None
    };
    Ok(Format {
        format_tag,
        channels: u16_at(2),
        sample_rate: u32::from_le_bytes(b[4..8].try_into().unwrap()),
        bits_per_sample: u16_at(14),
        block_align: u16_at(12),
        extensible,
    })
}

/// Ok(true) when the two files hold exactly the same audio; Ok(false) when
/// they differ; Err on a read or parse error (treated as "different").
pub fn same_audio(a: &Path, b: &Path) -> Result<bool, String> {
    let read = |p: &Path| std::fs::read(p).map_err(|e| format!("{}: {}", p.display(), e));
    let (ba, bb) = (read(a)?, read(b)?);
    let (fa, da) = parse(&ba).map_err(|e| format!("{}: {}", a.display(), e))?;
    let (fb, db) = parse(&bb).map_err(|e| format!("{}: {}", b.display(), e))?;
    Ok(fa == fb && da == db)
}

#[cfg(test)]
pub(crate) mod tests {
    use super::*;

    /// A float32 WAV image; `peak` adds a PEAK chunk (as libsndfile does)
    /// before the data, with the given "timestamp".
    pub(crate) fn wav(rate: u32, channels: u16, samples: &[f32], peak: Option<u32>) -> Vec<u8> {
        let mut fmt = Vec::new();
        fmt.extend_from_slice(&3u16.to_le_bytes()); // IEEE float
        fmt.extend_from_slice(&channels.to_le_bytes());
        fmt.extend_from_slice(&rate.to_le_bytes());
        fmt.extend_from_slice(&(rate * 4 * channels as u32).to_le_bytes());
        fmt.extend_from_slice(&(4 * channels).to_le_bytes());
        fmt.extend_from_slice(&32u16.to_le_bytes());
        let data: Vec<u8> = samples.iter().flat_map(|s| s.to_le_bytes()).collect();
        let mut chunks = Vec::new();
        let mut push = |id: &[u8], body: &[u8]| {
            chunks.extend_from_slice(id);
            chunks.extend_from_slice(&(body.len() as u32).to_le_bytes());
            chunks.extend_from_slice(body);
            if body.len() % 2 == 1 {
                chunks.push(0);
            }
        };
        push(b"fmt ", &fmt);
        if let Some(ts) = peak {
            let mut p = Vec::new();
            p.extend_from_slice(&1u32.to_le_bytes());
            p.extend_from_slice(&ts.to_le_bytes());
            p.extend_from_slice(&1.0f32.to_le_bytes());
            p.extend_from_slice(&0u32.to_le_bytes());
            push(b"PEAK", &p);
        }
        push(b"data", &data);
        let mut out = b"RIFF".to_vec();
        out.extend_from_slice(&((4 + chunks.len()) as u32).to_le_bytes());
        out.extend_from_slice(b"WAVE");
        out.extend_from_slice(&chunks);
        out
    }

    fn same(a: &[u8], b: &[u8]) -> Result<bool, String> {
        let (fa, da) = parse(a)?;
        let (fb, db) = parse(b)?;
        Ok(fa == fb && da == db)
    }

    const S: [f32; 6] = [0.0, 0.5, -0.25, 1.0e-7, -1.0, 0.125];

    #[test]
    fn peak_timestamp_alone_is_the_same_audio() {
        let a = wav(48_000, 1, &S, Some(1111));
        let b = wav(48_000, 1, &S, Some(2222));
        assert_ne!(a, b, "the bytes differ");
        assert_eq!(same(&a, &b), Ok(true));
        assert_eq!(same(&a, &wav(48_000, 1, &S, None)), Ok(true));
    }

    #[test]
    fn one_sample_differs() {
        let mut s2 = S;
        s2[3] = f32::from_bits(S[3].to_bits() + 1); // one ulp
        assert_eq!(same(&wav(48_000, 1, &S, None), &wav(48_000, 1, &s2, None)), Ok(false));
    }

    #[test]
    fn rate_channels_length_differ() {
        let a = wav(48_000, 1, &S, None);
        assert_eq!(same(&a, &wav(44_100, 1, &S, None)), Ok(false));
        assert_eq!(same(&a, &wav(48_000, 2, &S, None)), Ok(false));
        assert_eq!(same(&a, &wav(48_000, 1, &S[..4], None)), Ok(false));
    }

    #[test]
    fn subtype_differs() {
        let a = wav(48_000, 1, &S, None);
        let mut b = a.clone();
        b[20] = 1; // format tag 3 (float) -> 1 (PCM), same bytes otherwise
        assert_eq!(same(&a, &b), Ok(false));
    }

    #[test]
    fn extensible_guid_is_compared() {
        let mk = |guid0: u8| {
            let mut fmt = vec![0u8; 40];
            fmt[0..2].copy_from_slice(&WAVE_FORMAT_EXTENSIBLE.to_le_bytes());
            fmt[2..4].copy_from_slice(&1u16.to_le_bytes());
            fmt[4..8].copy_from_slice(&48_000u32.to_le_bytes());
            fmt[12..14].copy_from_slice(&4u16.to_le_bytes());
            fmt[14..16].copy_from_slice(&32u16.to_le_bytes());
            fmt[16..18].copy_from_slice(&22u16.to_le_bytes());
            fmt[18..20].copy_from_slice(&32u16.to_le_bytes());
            fmt[24] = guid0;
            let mut out = b"RIFF\0\0\0\0WAVEfmt ".to_vec();
            out.extend_from_slice(&40u32.to_le_bytes());
            out.extend_from_slice(&fmt);
            out.extend_from_slice(b"data");
            out.extend_from_slice(&4u32.to_le_bytes());
            out.extend_from_slice(&0.5f32.to_le_bytes());
            out
        };
        assert_eq!(same(&mk(3), &mk(3)), Ok(true));
        assert_eq!(same(&mk(3), &mk(1)), Ok(false));
    }

    #[test]
    fn malformed_is_an_error() {
        let a = wav(48_000, 1, &S, None);
        assert!(parse(b"RIFX\0\0\0\0WAVE").is_err());
        assert!(parse(&a[..a.len() - 3]).is_err(), "truncated data chunk");
        let no_data = &a[..12 + 8 + 16];
        assert!(parse(no_data).is_err(), "no data chunk");
        let mut two = a.clone();
        two.extend_from_slice(&a[12 + 8 + 16..]); // a second data chunk
        assert!(parse(&two).is_err(), "two data chunks");
    }

    #[test]
    fn same_audio_reads_files_and_errors_on_missing() {
        let d = std::env::temp_dir().join(format!("f628-wav-{}", std::process::id()));
        std::fs::create_dir_all(&d).unwrap();
        std::fs::write(d.join("a.wav"), wav(48_000, 1, &S, Some(1))).unwrap();
        std::fs::write(d.join("b.wav"), wav(48_000, 1, &S, Some(2))).unwrap();
        assert_eq!(same_audio(&d.join("a.wav"), &d.join("b.wav")), Ok(true));
        assert!(same_audio(&d.join("a.wav"), &d.join("missing.wav")).is_err());
        std::fs::remove_dir_all(&d).unwrap();
    }
}
