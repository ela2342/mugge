# Decisions Index

Generated from the per-item files in `decisions/` (the source of truth). Do NOT run `scripts/split-monoliths.py`: it would overwrite newer per-item files from stale monoliths (F-297).

| ID | Date | Summary |
|----|------|--------|
| [D-001](decisions/D-001.md) | 2026-03-08 | Combined minimum-phase FIR filters instead of IIR crossover |
| [D-002](decisions/D-002.md) | 2026-03-08 | Dual chunksize — 2048 (DJ) vs 512 (Live) |
| [D-003](decisions/D-003.md) | 2026-03-08 | 16,384-tap FIR filters at 48kHz |
| [D-004](decisions/D-004.md) | 2026-03-08 | Two independent subwoofers with per-sub correction |
| [D-005](decisions/D-005.md) | 2026-03-08 | Team composition — Live Audio Engineer and Technical Writer on core team |
| [D-006](decisions/D-006.md) | 2026-03-08 | Expanded team — Security Specialist, UX Specialist, Product Owner; Architect gets real-time performance scope |
| [D-007](decisions/D-007.md) | 2026-03-08 | D-001, D-002, D-003 are conditional pending hardware validation |
| [D-008](decisions/D-008.md) | 2026-03-08 | Per-venue measurement — all corrections regenerated fresh at each location |
| [D-009](decisions/D-009.md) | 2026-03-08 | Zero-gain correction filters — cut only, -0.5dB safety margin |
| [D-010](decisions/D-010.md) | 2026-03-08 | Speaker profiles and configurable crossover |
| [D-011](decisions/D-011.md) | 2026-03-08 | Live mode chunksize 256 + PipeWire quantum 256 |
| [D-012](decisions/D-012.md) | 2026-03-08 | Flight case thermal management — active cooling on Pi mandatory |
| [D-013](decisions/D-013.md) | 2026-03-08 | PREEMPT_RT kernel mandatory for production use |
| [D-014](decisions/D-014.md) | 2026-03-08 | Hardware limiter — deferred |
| [D-015](decisions/D-015.md) | 2026-03-08 | Stock PREEMPT kernel for development — PREEMPT_RT deferred pending Reaper bug fix |
| [D-016](decisions/D-016.md) | 2026-03-09 | Measurement pipeline uses both REW and Python |
| [D-017](decisions/D-017.md) | 2026-03-09 | ~~Offline venue operation — no Internet required at runtime~~ WITHDRAWN |
| [D-018](decisions/D-018.md) | 2026-03-09 | wayvnc replaces RustDesk as sole remote desktop solution |
| [D-019](decisions/D-019.md) | 2026-03-09 | Hercules USB-MIDI only — Bluetooth scrapped for production |
| [D-020](decisions/D-020.md) | 2026-03-09 | Web UI Architecture — FastAPI + Raw PCM Streaming + Browser-Side Analysis |
| [D-021](decisions/D-021.md) | 2026-03-09 | PREEMPT_RT with V3D GPU driver disabled for production |
| [D-022](decisions/D-022.md) | 2026-03-10 | PREEMPT_RT with hardware V3D GL — software rendering no longer required |
| [D-023](decisions/D-023.md) | 2026-03-10 | Reproducible Test Protocol — version-controlled state, scripted tests, deploy-and-reboot |
| [D-024](decisions/D-024.md) | 2026-03-10 | Testing DoD requires QE approval of both test protocol and execution record |
| [D-025](decisions/D-025.md) | 2026-03-10 | Deployment sequencing — one change at a time |
| [D-026](decisions/D-026.md) | 2026-03-10 | Mixxx launch script must include PipeWire readiness probe |
| [D-027](decisions/D-027.md) | 2026-03-10 | TK-061 libjack alternatives is won't-fix — pw-jack is the permanent solution |
| [D-028](decisions/D-028.md) | 2026-03-11 | Preset recall for fixed installations alongside D-008 per-venue measurement |
| [D-029](decisions/D-029.md) | 2026-03-11 | D-009 amendment — per-speaker-identity boost budget with compensating global attenuation |
| [D-031](decisions/D-031.md) | 2026-03-11 | Mandatory subsonic driver protection in all speaker configurations |
| [D-032](decisions/D-032.md) | 2026-03-12 | Web UI requires HTTPS for AudioWorklet secure context |
| [D-033](decisions/D-033.md) | 2026-03-12 | Incremental Nix adoption — staged path from Trixie to reproducible builds |
| [D-034](decisions/D-034.md) | 2026-03-13 | Temporary bass shelf on Bose sub — LowShelf 70 Hz +6 dB Q=0.7 |
| [D-035](decisions/D-035.md) | 2026-03-13 | Measurement safety is software-only; production safety remains D-014 scope |
| [D-036](decisions/D-036.md) | 2026-03-14 | Measurement workflow uses central daemon architecture |
| [D-037](decisions/D-037.md) | 2026-03-15 | TK-236 resolution — pcm-bridge uses scripted pw-link for port wiring |
| [D-038](decisions/D-038.md) | 2026-03-15 | Generalize pcm-bridge for capture mode — multi-instance architecture |
| [D-039](decisions/D-039.md) | 2026-03-16 | GraphManager is sole PipeWire session manager — no WirePlumber, WHAT not HOW, daemon subsystem |
| [D-040](decisions/D-040.md) | 2026-03-16 | Abandon CamillaDSP — pure PipeWire filter-chain pipeline |
| [D-041](decisions/D-041.md) | 2026-03-17 | One-based channel and port indexing universally |
| [D-042](decisions/D-042.md) | 2026-03-17 | q1024 default for all modes until q256 production-stable |
| [D-043](decisions/D-043.md) | 2026-03-20 | Amend D-039 — WirePlumber retained for device management, linking disabled |
| [D-044](decisions/D-044.md) | 2026-03-24 | Single-clock timestamp architecture — PW graph clock propagation |
| [D-045](decisions/D-045.md) | 2026-03-24 | Project identity — mugge |
| [D-046](decisions/D-046.md) | 2026-03-25 | FFT default 4096, user-selectable with 4 presets |
| [D-047](decisions/D-047.md) | 2026-03-25 | Level meters show both peak AND RMS with PPM ballistics |
| [D-048](decisions/D-048.md) | 2026-03-25 | Display-side auto-ranging Y axis supersedes gain compensation |
| [D-049](decisions/D-049.md) | 2026-03-25 | Level-bridge / pcm-bridge separation for 24-channel metering, revised 2026-03-26 |
| [D-050](decisions/D-050.md) | 2026-03-26 | GM as audio session state manager — unified mode transitions |
| [D-051](decisions/D-051.md) | 2026-03-27 | Dynamic filter-chain config per speaker design |
| [D-052](decisions/D-052.md) | 2026-03-27 | ISO 226 baked into FIR target curve — entire chain minimum-phase |
| [D-053](decisions/D-053.md) | 2026-03-27 | Profile switching safety flow mandatory |
| [D-054](decisions/D-054.md) | 2026-03-27 | 4-way stereo in scope — configurable per-profile channel assignment |
| [D-055](decisions/D-055.md) | 2026-03-28 | Amend D-031 — no IIR on signal chain; HPF baked into FIR |
| [D-056](decisions/D-056.md) | 2026-03-28 | WirePlumber removal — spike required before decision |
| [D-057](decisions/D-057.md) | 2026-03-28 | One bridge instance per audio source |
| [D-058](decisions/D-058.md) | 2026-03-28 | GM as process supervisor for signal-chain services — target architecture |
| [D-059](decisions/D-059.md) | 2026-03-28 | No unsafe code in Rust binaries |
| [D-060](decisions/D-060.md) | 2026-03-29 | Local CA for TLS — replacing self-signed certificates |
| [D-061](decisions/D-061.md) | 2026-03-30 | GM manages PipeWire and WirePlumber lifecycle — target architecture amendment |
| [D-062](decisions/D-062.md) | 2026-03-30 | First-Boot / Active Config Architecture — Symlink-Based Coefficient Management |
| [D-063](decisions/D-063.md) | 2026-03-30 | 8-Channel Filter-Chain Convolver with Universal Audio Gate |
| [D-064](decisions/D-064.md) | 2026-04-04 | NixOS VM Test Framework for CI Smoke Testing |
| [D-065](decisions/D-065.md) | 2026-04-19 | Remove WirePlumber 90-no-auto-link.conf |
| [D-067](decisions/D-067.md) | 2026-10-24 | Documentation-only PRs are exempt from the Rule 13 CI requirement |
| [D-068](decisions/D-068.md) | 2026-10-24 | US-163 local test suites run after the install, not as a pre-erase gate |
| [D-069](decisions/D-069.md) | 2026-10-25 | Pi 5 platform baseline under NixOS |
| [D-070](decisions/D-070.md) | 2026-10-25 | Supervised home-lab first-session exception to the Pi 5 amps-on list |
| [D-072](decisions/D-072.md) | 2026-11-28 | Active priority = graphics and real time kernel |
| [D-073](decisions/D-073.md) | 2026-11-28 | The standing merge consent covers docs-only PRs |
| [D-074](decisions/D-074.md) | 2026-11-28 | The cache setup is top priority; the cachix token stays in ~/.zshenv |
| [D-075](decisions/D-075.md) | 2026-11-28 | The automated Mixxx test is cancelled; a manual Mixxx check comes later |
| [D-076](decisions/D-076.md) | 2026-11-28 | Mixxx is made ready for the owner; the owner is the load |
| [D-077](decisions/D-077.md) | 2026-11-28 | The gen-6 fallback is given up early |
| [D-078](decisions/D-078.md) | 2026-11-28 | Data-based digital gain limits replace level cap H for the supervised home-lab session (amends D-070) |
| [D-079](decisions/D-079.md) | 2026-11-28 | US-172 stays open until F-549 is fixed |
| [D-080](decisions/D-080.md) | 2026-11-28 | Mixxx moves to a main-branch build with native PipeWire |
| [D-081](decisions/D-081.md) | 2026-11-28 | D-065 rejected; the D-043 split is binding again |
| [D-082](decisions/D-082.md) | 2026-11-28 | T3 runs for releases only |
| [D-085](decisions/D-085.md) | 2026-11-28 | Workstream PRs instead of many small PRs |
| [D-086](decisions/D-086.md) | 2026-11-28 | Mac disk stop line at 5 GiB |
| [D-087](decisions/D-087.md) | 2026-11-28 | The whole graph syncs to the USBStreamer clock |
| [D-088](decisions/D-088.md) | 2026-11-28 | FIR length stays 16,384 taps |
| [D-089](decisions/D-089.md) | 2026-11-28 | Pi-first testing |
| [D-090](decisions/D-090.md) | 2026-11-28 | ReplayGain off in Mixxx |
| [D-091](decisions/D-091.md) | 2026-11-28 | Skip the qcow2 compaction |
| [D-092](decisions/D-092.md) | 2026-11-28 | Test as is, without active cooling, for now |
| [D-093](decisions/D-093.md) | 2026-11-28 | Mixxx library integrations off |
| [D-094](decisions/D-094.md) | 2026-11-28 | Hide the Mixxx top menu bar |
| [D-095](decisions/D-095.md) | 2026-11-28 | No AAC/M4A for now |
| [D-096](decisions/D-096.md) | 2026-11-28 | Defer the USB stick test |
| [D-097](decisions/D-097.md) | 2026-11-28 | Rename pi4audio to mugge |
| [D-098](decisions/D-098.md) | 2026-11-28 | Web UI on port 443 only |
| [D-099](decisions/D-099.md) | 2026-11-28 | Nix cleanup and GitHub-runner builds are a go |
| [D-100](decisions/D-100.md) | 2026-11-28 | No advisor sets rules on how the owner uses the UI or the browser |
| [D-101](decisions/D-101.md) | 2026-11-28 | A limiter protecting each speaker channel |
| [D-102](decisions/D-102.md) | 2026-11-28 | Build the per-speaker limiter, design r4 |
| [D-103](decisions/D-103.md) | 2026-11-28 | A working Mixxx first |
| [D-104](decisions/D-104.md) | 2026-11-28 | Fix the filter gaps while waiting |
| [D-105](decisions/D-105.md) | 2026-11-28 | Security conditions must be proportional |
| [D-106](decisions/D-106.md) | 2026-11-28 | The simple filter deploy |
| [D-107](decisions/D-107.md) | 2026-11-28 | Stay on 1c-native while the Mixxx build is fixed |
| [D-108](decisions/D-108.md) | 2026-11-29 | One quantum of 256 for all modes on the Pi 5 |
| [D-109](decisions/D-109.md) | 2026-11-29 | Resume the per-speaker limiter |
