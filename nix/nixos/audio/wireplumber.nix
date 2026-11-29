# wireplumber.nix — WirePlumber config fragments for the Pi 4 Audio Workstation
#
# Deploys all WirePlumber configuration from configs/wireplumber/:
#   50  — Disable ACP for USBStreamer (static adapters handle it)
#   52  — Lower UMIK-1 priority (measurement mic, not a driver)
#   53  — Lua script: deny unauthorized USBStreamer ALSA access
#   54  — Disable all other ALSA cards (US-163; boards with
#         mugge.board.hat.blockHifiberry only, i.e. the Pi 5)
#   55  — Lua script: never auto-link playback streams, never pick the
#         USBStreamer or convolver as default sink (F-318); a second layer
#         since F-551
#   56  — F-551: no WirePlumber linking at all (GM is the only linker,
#         D-043); every non-linking part of policy.standard re-required
#
# D-040: 51-loopback-disable-acp.conf REMOVED — CamillaDSP abandoned,
# snd-aloop not loaded, no ALSA Loopback device to disable.
#
# D-065: 90-no-auto-link.conf REMOVED — policy.standard=disabled was too
# broad, disabling ALL WP format negotiation (not just linking). This
# prevented node activation and port creation (F-292 root cause). The two
# remaining anti-bypass layers (node.autoconnect=false + GM reconciler
# cleanup) are sufficient.
#
# Uses the NixOS WirePlumber module's configPackages + extraScripts
# options, which deploy files via XDG_DATA_DIRS where WirePlumber
# actually searches. The previous environment.etc approach placed files
# in /etc/wireplumber/ which is NOT in WirePlumber's NixOS search path.
{ config, lib, pkgs, ... }:

let
  # Build a config package from the raw .conf files in configs/wireplumber/.
  # configPackages expects packages with share/wireplumber/ trees.
  wpConfigPkg = pkgs.runCommand "pi4audio-wireplumber-config" { } ''
    mkdir -p $out/share/wireplumber/wireplumber.conf.d
    cp ${../../../configs/wireplumber/50-usbstreamer-disable-acp.conf} \
       $out/share/wireplumber/wireplumber.conf.d/50-usbstreamer-disable-acp.conf
    cp ${../../../configs/wireplumber/52-umik1-low-priority.conf} \
       $out/share/wireplumber/wireplumber.conf.d/52-umik1-low-priority.conf
    cp ${../../../configs/wireplumber/53-deny-usbstreamer-alsa.conf} \
       $out/share/wireplumber/wireplumber.conf.d/53-deny-usbstreamer-alsa.conf
    cp ${../../../configs/wireplumber/55-mugge-no-bypass.conf} \
       $out/share/wireplumber/wireplumber.conf.d/55-mugge-no-bypass.conf
    cp ${../../../configs/wireplumber/56-mugge-no-wp-linking.conf} \
       $out/share/wireplumber/wireplumber.conf.d/56-mugge-no-wp-linking.conf
  '';

  # US-163: separate package so the Pi 4 configuration is unchanged.
  wpBlockCardsPkg = pkgs.runCommand "pi4audio-wireplumber-block-cards" { } ''
    mkdir -p $out/share/wireplumber/wireplumber.conf.d
    cp ${../../../configs/wireplumber/54-disable-other-alsa-cards.conf} \
       $out/share/wireplumber/wireplumber.conf.d/54-disable-other-alsa-cards.conf
  '';
in
{
  # WirePlumber is enabled automatically by services.pipewire on NixOS.
  # Config fragments via configPackages (XDG_DATA_DIRS).
  services.pipewire.wireplumber.configPackages = [ wpConfigPkg ]
    ++ lib.optional config.mugge.board.hat.blockHifiberry wpBlockCardsPkg;

  # Lua scripts referenced by 53-deny-usbstreamer-alsa.conf and
  # 55-mugge-no-bypass.conf.
  # extraScripts deploys to share/wireplumber/scripts/ in XDG_DATA_DIRS.
  services.pipewire.wireplumber.extraScripts = {
    "deny-usbstreamer-alsa.lua" =
      builtins.readFile ../../../configs/wireplumber/scripts/deny-usbstreamer-alsa.lua;
    "mugge-no-bypass.lua" =
      builtins.readFile ../../../configs/wireplumber/scripts/mugge-no-bypass.lua;
  };
}
