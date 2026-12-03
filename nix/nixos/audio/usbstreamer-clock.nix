# usbstreamer-clock.nix — F-574: the USBStreamer clock selector is pinned to
# Internal on the first add of the card in a boot, and read back on every
# later add (nix/pkgs/usbstreamer-clock-pin.nix; ruling: team-lead from Arch
# + AE). Started by udev like usb-audio-irq-prio.nix. It does not block
# PipeWire: no ordering or Requires on it; a failed read-back is a failed
# unit (and a pre-amps-on read, AE).
{ config, lib, pkgs, ... }:

let
  cfg = config.mugge.audio.usbstreamerClock;
  runDir = "mugge-usbstreamer-clock";
  pin = pkgs.callPackage ../../pkgs/usbstreamer-clock-pin.nix {
    amixer = "${pkgs.alsa-utils}/bin/amixer";
    marker = "/run/${runDir}";
  };
in
{
  options.mugge.audio.usbstreamerClock = {
    # Imported by configuration.nix (the audio stack). On by default on the
    # Pi 5; off on the Pi 4 (not verified there), as usbIrqPrio.
    enable = lib.mkOption {
      type = lib.types.bool;
      default = config.mugge.board.name == "pi5";
      defaultText = lib.literalExpression ''config.mugge.board.name == "pi5"'';
      description = "Pin the USBStreamer clock selector to Internal once per boot (F-574).";
    };
    cardId = lib.mkOption {
      type = lib.types.str;
      default = "USBStreamer";
      readOnly = true;
      description = "ALSA card id the udev rule matches (the script matches the same id).";
    };
    script = lib.mkOption {
      type = lib.types.package;
      default = pin;
      readOnly = true;
      description = "The pin script (checks.f574-usbstreamer-clock asserts the unit runs it).";
    };
  };

  config = lib.mkIf cfg.enable {
    systemd.services.usbstreamer-clock = {
      description = "F-574: USBStreamer clock selector -> Internal (first add of a boot), read-back on later adds";
      serviceConfig = {
        Type = "oneshot";
        ExecStart = "${cfg.script}";
        # The first-add marker lives until the next boot, not just the run.
        RuntimeDirectory = runDir;
        RuntimeDirectoryPreserve = "yes";
      };
    };

    # Start the unit on every add of the card (boot and re-plug).
    services.udev.extraRules = ''
      # F-574: USBStreamer card -> pin / read back its clock selector.
      SUBSYSTEM=="sound", KERNEL=="card*", ATTR{id}=="${cfg.cardId}", ACTION=="add", TAG+="systemd", ENV{SYSTEMD_WANTS}+="usbstreamer-clock.service"
    '';
  };
}
