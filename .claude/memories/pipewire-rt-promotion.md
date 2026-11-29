# PipeWire RT Promotion Model

## Topic: JACK client RT promotion — correct vs wrong approach (2026-03-27)

**Context:** F-033 investigation (JACK thread RT promotion for Mixxx/Reaper).
Worker-3 discovered the correct pattern through trial and error.

**Learning:** PipeWire's RT model promotes individual callback threads inside
client processes. The client process itself should NOT be globally RT.

**Wrong approach:** Setting `CPUSchedulingPolicy=fifo` on a JACK client service
(Mixxx, Reaper) or wrapping with `chrt -f 70 pw-jack mixxx`. This makes ALL
application threads FIFO (GUI, database, library scanner) — causes harmful
priority inversion.

**Correct approach:** Add these to the client's systemd service unit:
```ini
LimitRTPRIO=88
LimitMEMLOCK=infinity
```
This gives PipeWire *permission* to promote only the data/bridge thread to
FIFO via its RT module. The application's own threads remain SCHED_OTHER.

**Important distinction:**
- **PipeWire daemon** (`pipewire.service`): `CPUSchedulingPolicy=fifo` is
  correct because ALL PW daemon threads should be RT. This is the F-020
  workaround pattern.
- **JACK clients** (Mixxx, Reaper, signal-gen): Only resource limits
  (`LimitRTPRIO`, `LimitMEMLOCK`) are needed. PW promotes the specific
  callback threads itself.

**Model service:** `pi4audio-signal-gen.service` (lines 23-36) documents this
pattern correctly.

**Source:** worker-3, F-033 investigation.
**Tags:** pipewire, rt, fifo, jack, mixxx, reaper, signal-gen, systemd,
LimitRTPRIO, LimitMEMLOCK, priority-inversion, f-033, f-020

## Topic: RT soft-hrtimer starvation of the PipeWire driver (F-549, 2026-11-28)

**Context:** audible dropouts on all outputs of the Pi 5, on GraphManager's 5-second timer grid. The architect found the
root cause from an ftrace (live/architect/arch-F549-root-cause-TL1b-r1.md, sha256 35f8285f).

**Learning:**
- Our PREEMPT_RT kernel has no `ktimers` thread. PipeWire's ALSA driver is woken by a timerfd, which on RT is a SOFT
  hrtimer. It runs in softirq context: ksoftirqd at SCHED_OTHER, or an rcuc/irq thread at FIFO <= 50.
- Any RT task above that starves the wakeup. Here GraphManager's `pw-dump` child inherited GM's SCHED_FIFO 80 and ran
  for 27 ms: the PipeWire driver stalled and every output dropped out.
- Rule: RT services set `CPUSchedulingResetOnFork=true` (their children run SCHED_OTHER) and do not spawn heavy
  subprocesses periodically.
- Fix decided (AE R3, architect): GraphManager runs entirely at SCHED_OTHER (watchdog included; its mute goes
  through PW's main loop anyway), plus `CPUSchedulingResetOnFork=true` as defence in depth; GM no longer runs a periodic
  `pw-dump`.
- The USBStreamer's IRQ thread (`xhci-hcd:usb1`) runs at FIFO 50, below every audio thread, until worker-10's FIX-1.

**Method that found it:** pw-profiler log columns 1 (period), 2 (driver end) and 3 (hardware delay), plus ftrace events
softirq vec=8, `hrtimer_expire_entry` with function=timerfd_tmrproc, `sched_wakeup` of the data-loop tid, and
`sched_switch`.

**Source:** architect (F-549), 2026-11-28.
**Tags:** PREEMPT_RT, softirq, hrtimer, timerfd, SCHED_FIFO, CPUSchedulingResetOnFork, pw-dump, GraphManager,
dropouts, xhci, IRQ priority, ftrace, pw-profiler
