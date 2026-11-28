# dj-autostart.nix — the Pi 5 comes up as a DJ workstation by itself (US-183)
#
# Owner, 2026-11-28: "What I actually do want is for the setup to come up
# automatically. No manual test scaffolding, as this is a test scenario
# identical to production anyways. Needs to expose the web UI too."
#
# After a plain reboot: greetd -> labwc -> its autostart starts mixxx.service
# -> Mixxx full-screen, with no dialog. GraphManager is already in DJ mode at
# quantum 1024 (production.nix, main.rs set_quantum_for_mode) and links Mixxx
# by its dj table: Master out_0/out_1 -> convolver mains + subs, Headphones
# out_4/out_5 -> convolver AUX4/5. The web UI and port 8080 are production.nix
# and network.nix, unchanged. Gains and the gate are not touched: the boot
# comes up with every gain_* at the .conf default (0, D-063) and the gate
# closed, Mixxx or no Mixxx (AE 60e81d98).
#
# Settings are declarative (mixxx-preseed, before every Mixxx start):
#   soundconfig.xml  replaced from configs/mixxx/soundconfig.xml. The JACK
#                    device is "USBStreamer 8ch Output": PortAudio's JACK host
#                    lists only clients with PHYSICAL ports as devices, so the
#                    convolver (a filter) is not offered and Mixxx would show
#                    "No Output Devices" (worker-5 MX1, 2026-11-28). PortAudio's
#                    own connects to it are no-ops under F-318
#                    jack.self-connect-mode = ignore-external (proven by
#                    nix/checks/jack-self-connect.nix, whose positive control is
#                    exactly a client linked to the USBStreamer); GM alone links
#                    Mixxx into the convolver. MX1 showed that link set.
#   mixxx.cfg        the keys in configs/mixxx/mixxx-managed.cfg are set; all
#                    other keys (the user's preferences) are kept.
#   mixxxdb.sqlite   copied only if absent: Mixxx's own schema plus one library
#                    directory (~/Music), so no "choose library" dialog.
# Not tmpfiles C/C+: in systemd 258.3, C+ never replaces an existing file.
{ config, lib, pkgs, ... }:

let
  cfg = config.mugge.dj.autostart;
  home = config.users.users.ela.home;
  mixxxHome = "${home}/.mixxx";
  musicDir = "${home}/Music";
  mixxx = pkgs.mixxx;
  pwJack = "${config.services.pipewire.package.jack}/bin/pw-jack";
  preseedPy = ../../scripts/mixxx/mixxx_preseed.py;

  managedCfg = pkgs.replaceVars ../../configs/mixxx/mixxx-managed.cfg {
    # [Config] Version == VersionStore::version(): not a first run, no
    # upgrade path (Mixxx upgrade.cpp).
    MIXXX_VERSION = mixxx.version;
  };
  soundconfig = ../../configs/mixxx/soundconfig.xml;

  # Built once, in the store, from the schema of the Mixxx that runs.
  seedDb = pkgs.runCommand "mixxx-seed-db-${mixxx.version}" {
    nativeBuildInputs = [ pkgs.python3 ];
  } ''
    mkdir -p $out
    python3 ${preseedPy} build-db --schema ${mixxx.src}/res/schema.xml \
      --music-dir ${musicDir} --out $out/mixxxdb.sqlite
  '';

  # Mixxx shows a sound-device dialog if its JACK device is missing at start
  # (the USBStreamer sink, soundconfig.xml), and GM links it into the
  # convolver. So wait (<= 30 s) for BOTH nodes before starting Mixxx (AD N4).
  waitNodes = pkgs.writeShellScript "mixxx-wait-nodes" ''
    for i in $(${pkgs.coreutils}/bin/seq 1 60); do
      n=$(${config.services.pipewire.package}/bin/pw-cli ls Node 2>/dev/null)
      echo "$n" | ${pkgs.gnugrep}/bin/grep -q 'node.name = "pi4audio-convolver"' \
        && echo "$n" | ${pkgs.gnugrep}/bin/grep -q 'node.name = "alsa_output.usb-MiniDSP_USBStreamer' && exit 0
      ${pkgs.coreutils}/bin/sleep 0.5
    done
    echo "pi4audio-convolver or USBStreamer node not present after 30 s" >&2
    exit 1
  '';
in
{
  options.mugge.dj.autostart.enable = lib.mkOption {
    type = lib.types.bool;
    default = config.mugge.board.name == "pi5";
    defaultText = lib.literalExpression ''config.mugge.board.name == "pi5"'';
    description = "Start Mixxx full-screen from the labwc session at boot, with declarative settings (US-183).";
  };

  config = lib.mkIf cfg.enable {
    systemd.tmpfiles.rules = [
      "d ${musicDir} 0755 ela users - -"
    ];

    systemd.user.services.mixxx-preseed = {
      description = "Declarative Mixxx settings (US-183)";
      serviceConfig = {
        Type = "oneshot";
        ExecStart = lib.concatStringsSep " " [
          "${pkgs.python3}/bin/python3" "-I" "${preseedPy}" "install"
          "--home" mixxxHome
          "--soundconfig" "${soundconfig}"
          "--managed-cfg" "${managedCfg}"
          "--db" "${seedDb}/mixxxdb.sqlite"
        ];
      };
    };

    # Started by the labwc autostart (below), which first imports
    # WAYLAND_DISPLAY into the user manager. graphical-session.target cannot
    # be used: it refuses manual start (display.nix).
    systemd.user.services.mixxx = {
      description = "Mixxx DJ (US-183 autostart)";
      requires = [ "mixxx-preseed.service" ];
      wants = [ "pipewire.service" "wireplumber.service" "pi4audio-graph-manager.service" ];
      after = [ "mixxx-preseed.service" "pipewire.service" "wireplumber.service" "pi4audio-graph-manager.service" ];
      # Architect A2: a crash loop (GPU, JACK) ends in a failed unit, not endless restarts.
      startLimitIntervalSec = 120;
      startLimitBurst = 3;
      serviceConfig = {
        Type = "simple";
        ExecStartPre = "${waitNodes}";
        # Never --start-autodj: nothing plays by itself (AE 60e81d98 P3).
        ExecStart = "${pwJack} ${mixxx}/bin/mixxx --full-screen";
        Restart = "on-failure";
        RestartSec = 5;
      };
    };

    environment.etc."xdg/labwc/autostart".text = lib.mkAfter ''
      ${pkgs.systemd}/bin/systemctl --user --no-block start mixxx.service
    '';
  };
}
