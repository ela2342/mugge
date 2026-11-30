# usbstreamer-clock.nix — F-574: the USBStreamer clock selector is pinned to
# Internal before every PipeWire start (nix/pkgs/usbstreamer-clock-pin.nix).
{ config, lib, pkgs, ... }:

let
  cfg = config.mugge.audio.usbstreamerClock;
  pin = pkgs.callPackage ../../pkgs/usbstreamer-clock-pin.nix {
    amixer = "${pkgs.alsa-utils}/bin/amixer";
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
      description = "Pin the USBStreamer clock selector to Internal before PipeWire starts (F-574).";
    };
    script = lib.mkOption {
      type = lib.types.package;
      default = pin;
      readOnly = true;
      description = "The pin script (checks.f574-usbstreamer-clock asserts the unit runs it).";
    };
  };

  config = lib.mkIf cfg.enable {
    systemd.user.services.pipewire.serviceConfig.ExecStartPre = [ "${cfg.script}" ];
  };
}
