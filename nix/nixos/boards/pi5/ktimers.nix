# ktimers.nix — kernel timer threads at FIFO 87 on the Pi 5: GENERAL HARDENING
# (WS-B, Architect), NOT part of the audio clock path.
#
# Owner, binding (D-087): "There shouldn't even be anything timer driven here,
# the whole graph syncs to the USBStreamer clock!" The clock path is the
# USBStreamer IRQ (WS-A); no timer is in it. This file only hardens the
# timerfd wakeups that remain outside it.
#
# Newer PREEMPT_RT kernels run the timer softirq in dedicated per-CPU
# `ktimers/N` threads (default FIFO 1). Architect ruling:
#   (a) the audio clock path is IRQ-driven (USBStreamer, xhci IRQ thread at
#       FIFO 90): no timer in that chain;
#   (b) hardening for every other timerfd-woken RT thread (PipeWire
#       timeouts, clients), so clients or control tasks cannot starve them:
#       ktimers/N at FIFO 87,
#       above the clients (83) and GM, BELOW PipeWire's data loop (88) and the
#       clock IRQ (90), so timer callbacks never preempt audio processing.
#       Never above 88.
# The oneshot finds the threads by name and is idempotent. If the kernel has
# no ktimers thread (to verify on the built 6.18.60 and the Pi), it logs that
# and exits 0; then (a) alone carries it.
{ config, lib, pkgs, ... }:

lib.mkIf (!config.mugge.bootstrap.minimal) {
  systemd.services.ktimers-priority = {
    description = "Kernel timer threads (ktimers/N) at SCHED_FIFO 87: hardening, not the clock path (WS-B, D-087)";
    wantedBy = [ "multi-user.target" ];
    after = [ "systemd-modules-load.service" ];
    serviceConfig = {
      Type = "oneshot";
      RemainAfterExit = true;
    };
    path = [ pkgs.procps pkgs.util-linux pkgs.gawk ];
    script = ''
      pids=$(ps -eLo tid=,comm= | awk '$2 ~ /^ktimers\/[0-9]+$/ {print $1}')
      if [ -z "$pids" ]; then
        echo "ktimers-priority: no ktimers/N thread on this kernel ($(uname -r)); nothing to set"
        exit 0
      fi
      for t in $pids; do
        chrt -f -p 87 "$t"
        echo "ktimers-priority: tid $t $(chrt -p "$t" | tr '\n' ' ')"
      done
    '';
  };
}
