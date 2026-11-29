# usb-audio-irq-prio.nix — RT priority of the USBStreamer's USB controller IRQ thread (F-549)
#
# Hardening next to the F-549 fix (Architect 35f8285f): the USB clock path
# sits above every audio thread, so no control-plane thread can delay it.
#
# On PREEMPT_RT every IRQ handler runs in a thread "irq/<n>-<action>" at
# SCHED_FIFO 50, below PipeWire's data loop (FIFO 88). The USBStreamer's
# period completions arrive through its xhci controller's IRQ thread, so
# that thread is raised above the audio graph (FIFO 90).
#
# The controller is found by walking sysfs from the USBStreamer's ALSA card,
# never by IRQ number (numbers differ between boards and boots):
#   /sys/class/sound/cardN (id == USBStreamer) -> device (USB interface)
#   -> up to the root hub usbB -> its parent is the host controller
#   -> every root hub of that controller gives an action name xhci-hcd:usbX
#   -> /proc/irq/<n>/xhci-hcd:usbX names the IRQ -> threads "irq/<n>-*".
# Fail-closed: anything but exactly one IRQ is an error (unit fails, logged).
#
# Trigger: udev starts the unit when the USBStreamer card appears (boot or
# re-plug). The controller's thread outlives a re-plug; re-running is
# idempotent.
{ config, lib, pkgs, ... }:

let
  cfg = config.mugge.audio.usbIrqPrio;

  script = pkgs.writeShellApplication {
    name = "usb-audio-irq-prio";
    # Every external command the script calls: coreutils (basename, cat,
    # dirname, readlink, sort, tr), util-linux (chrt), procps (ps), gnugrep,
    # gawk (awk; missing in WS-A gen 1, the unit failed with 127 on the Pi).
    runtimeInputs = [ pkgs.coreutils pkgs.util-linux pkgs.procps pkgs.gnugrep pkgs.gawk ];
    text = ''
      card_id=${lib.escapeShellArg cfg.cardId}
      prio=${toString cfg.priority}

      card=""
      for c in /sys/class/sound/card*; do
        if [ -r "$c/id" ] && [ "$(cat "$c/id")" = "$card_id" ]; then card=$c; fi
      done
      [ -n "$card" ] || { echo "F-549: no ALSA card with id $card_id" >&2; exit 1; }

      # Walk up from the card's device to the root hub (usbB).
      d=$(readlink -f "$card/device")
      while [ "$d" != / ] && ! [[ "$(basename "$d")" =~ ^usb[0-9]+$ ]]; do d=$(dirname "$d"); done
      [ "$d" != / ] || { echo "F-549: no USB root hub above $card" >&2; exit 1; }
      hcd=$(dirname "$d")
      echo "F-549: $card_id card=$card roothub=$(basename "$d") controller=$hcd"

      # Every root hub of this controller can name the shared IRQ action.
      irqs=()
      for hub in "$hcd"/usb*; do
        [[ "$(basename "$hub")" =~ ^usb[0-9]+$ ]] || continue
        for a in /proc/irq/*/"xhci-hcd:$(basename "$hub")"; do
          [ -e "$a" ] && irqs+=("$(basename "$(dirname "$a")")")
        done
      done
      mapfile -t irqs < <(printf '%s\n' "''${irqs[@]}" | sort -u | grep -v '^$' || true)
      [ "''${#irqs[@]}" -eq 1 ] || { echo "F-549: expected 1 controller IRQ, found ''${#irqs[@]}: ''${irqs[*]:-none}" >&2; exit 1; }
      irq=''${irqs[0]}

      tids=$(ps -eLo tid=,comm= | awk -v p="irq/$irq-" 'index($2, p) == 1 {print $1}')
      [ -n "$tids" ] || { echo "F-549: no IRQ thread for irq $irq" >&2; exit 1; }
      for t in $tids; do
        chrt -f -p "$prio" "$t"
        echo "F-549: irq $irq tid $t $(cat "/proc/$t/comm"): $(chrt -p "$t" | tr '\n' ' ')"
        chrt -p "$t" | grep -q "priority: $prio\$" || { echo "F-549: read-back failed for tid $t" >&2; exit 1; }
      done
    '';
  };
in
{
  options.mugge.audio.usbIrqPrio = {
    # Imported by configuration.nix (the audio stack), so never in the Pi 5
    # bootstrap. On by default on the Pi 5; off on the Pi 4 (not verified there).
    enable = lib.mkOption {
      type = lib.types.bool;
      default = config.mugge.board.name == "pi5";
      defaultText = lib.literalExpression ''config.mugge.board.name == "pi5"'';
      description = "FIFO priority for the USBStreamer's USB controller IRQ thread (F-549).";
    };
    cardId = lib.mkOption {
      type = lib.types.str;
      default = "USBStreamer";
      description = "ALSA card id whose USB host controller IRQ thread is raised.";
    };
    priority = lib.mkOption {
      type = lib.types.ints.between 1 99;
      default = 90;
      description = "SCHED_FIFO priority; must stay above PipeWire's data loop (88).";
    };
  };

  config = lib.mkIf cfg.enable {
    systemd.services.usb-audio-irq-prio = {
      description = "F-549: raise the USBStreamer USB controller IRQ thread to SCHED_FIFO ${toString cfg.priority}";
      serviceConfig = {
        Type = "oneshot";
        ExecStart = lib.getExe script;
      };
    };

    # Start the unit when the card appears (boot and re-plug).
    services.udev.extraRules = ''
      # F-549: USBStreamer card -> raise its USB controller IRQ thread.
      SUBSYSTEM=="sound", KERNEL=="card*", ATTR{id}=="${cfg.cardId}", ACTION=="add", TAG+="systemd", ENV{SYSTEMD_WANTS}+="usb-audio-irq-prio.service"
    '';
  };
}
