# mixxx-preseed.nix — US-183 AC2 drift test for the Pi 5 Mixxx autostart
#
# Runs scripts/mixxx/test_mixxx_preseed.py against the files the Pi 5
# production configuration really installs, taken from the evaluated units:
#   - the soundconfig.xml, managed mixxx.cfg keys and seeded mixxxdb.sqlite
#     named in mixxx-preseed's ExecStart (AE drift conditions: API JACK,
#     Master offset 0 width 2, Headphones offset 4 width 2, device = the
#     USBStreamer JACK client with F-318 ignore-external deployed; the managed key list exactly, no volume/gain key);
#   - mixxx's ExecStart (--full-screen, never --start-autodj) and the labwc
#     autostart (Mixxx started after WAYLAND_DISPLAY is imported);
#   - GraphManager's speaker channel count (its HP ports are out_<n>, out_<n+1>).
# Any failing test fails the build.
#
# Usage: nix build -L .#checks.aarch64-linux.mixxx-preseed
{ nixos }:

let
  inherit (nixos) pkgs config;
  lib = pkgs.lib;
  preseed = config.systemd.user.services.mixxx-preseed.serviceConfig.ExecStart;
  argOf = flag: let
    w = lib.splitString " " preseed;
    i = lib.lists.findFirstIndex (x: x == flag) null w;
  in builtins.elemAt w (i + 1);
  db = argOf "--db";
in
pkgs.runCommand "mixxx-preseed" {
  nativeBuildInputs = [ pkgs.python3 ];
  PRESEED_SOUNDCONFIG = argOf "--soundconfig";
  PRESEED_MANAGED_CFG = argOf "--managed-cfg";
  PRESEED_DB = db;
  PRESEED_SCHEMA = "${pkgs.mixxx.src}/res/schema.xml";
  MIXXX_VERSION = pkgs.mixxx.version;
  MUSIC_DIR = "${config.users.users.ela.home}/Music";
  SPEAKER_CHANNELS = toString config.services.pi4audio.graph-manager.speakerChannels;
  SOUND_JACK_DEVICE = "USBStreamer 8ch Output";
  # F-318: the deployed jack.conf.d fragments (the same files jack-self-connect.nix tests); read at build time.
  JACK_CONF_PKGS = toString config.services.pipewire.configPackages;
  MIXXX_EXECSTART = config.systemd.user.services.mixxx.serviceConfig.ExecStart;
  LABWC_AUTOSTART = config.environment.etc."xdg/labwc/autostart".text;
} ''
  export PYTHONDONTWRITEBYTECODE=1
  JACK_SELF_CONNECT=not-found
  for p in $JACK_CONF_PKGS; do
    if [ -d "$p/share/pipewire/jack.conf.d" ] && grep -qh '^ *jack\.self-connect-mode = ignore-external$' "$p"/share/pipewire/jack.conf.d/*.conf; then
      JACK_SELF_CONNECT=ignore-external
    fi
  done
  export JACK_SELF_CONNECT
  # The whole dir: the test imports mixxx_preseed.py from beside itself.
  python3 -I ${../../scripts/mixxx}/test_mixxx_preseed.py 2>&1 | tee $TMPDIR/log
  grep -q '^OK' $TMPDIR/log
  ! grep -q 'skipped' $TMPDIR/log || { echo "installed-file tests were skipped" >&2; exit 1; }
  cp $TMPDIR/log $out
''
