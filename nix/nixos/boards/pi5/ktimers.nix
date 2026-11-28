# ktimers.nix — kernel timer threads at FIFO 87 on the Pi 5 (WS-B, Architect)
#
# Newer PREEMPT_RT kernels run the timer softirq in dedicated per-CPU
# `ktimers/N` threads (default FIFO 1). Architect ruling (both layers):
#   (a) the audio clock path is IRQ-driven (USBStreamer, xhci IRQ thread at
#       FIFO 90): no timer in that chain;
#   (b) every remaining timerfd-woken RT thread (PipeWire timeouts, clients)
#       must not be starved by clients or control tasks: ktimers/N at FIFO 87,
#       above the clients (83) and GM, BELOW PipeWire's data loop (88) and the
#       clock IRQ (90), so timer callbacks never preempt audio processing.
#       Never above 88.
# The oneshot finds the threads by name and is idempotent. If the kernel has
# no ktimers thread (to verify on the built 6.18.60 and the Pi), it logs that
# and exits 0; then (a) alone carries it.
{ config, lib, pkgs, ... }:

lib.mkIf (!config.mugge.bootstrap.minimal) {
  systemd.services.ktimers-priority = {
    description = "Kernel timer threads (ktimers/N) at SCHED_FIFO 87 (WS-B)";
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
