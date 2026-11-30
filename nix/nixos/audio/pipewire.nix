# pipewire.nix — PipeWire audio stack for the Pi 4 Audio Workstation
#
# Enables PipeWire with ALSA, PulseAudio compat, and JACK bridge.
# Deploys all PipeWire config fragments from configs/pipewire/.
# F-020 workaround (SCHED_FIFO/88 via systemd override): Pi 4 only. On the
# Pi 5, module-rt direct (05-rt-direct.conf, F-358) puts only the data loop at
# FIFO 88; the main thread stays SCHED_OTHER (F-549 cleanup).
# Creates /etc/pi4audio/coeffs/ for FIR filter WAV files (pre-F-581, kept for
# rollback reads). F-581: the convolver reads /var/lib/mugge/coeffs/current/,
# seeded from the AE-reviewed set before PipeWire starts.
{ config, lib, pkgs, ... }:

let
  # D-063: Build Dirac (unity-passthrough) FIR coefficient WAVs at Nix build
  # time.  All 16384-sample Dirac impulses — uniform tap length matching
  # speaker FIR channels.  tmpfiles 'C' rules below copy them to
  # /etc/pi4audio/coeffs/ only if no venue-specific coefficients are present.
  # dirac.wav is the permanent identity coefficient for HP/IEM channels.
  diracCoeffs = pkgs.runCommand "pi4audio-dirac-coeffs" {
    nativeBuildInputs = [ pkgs.python3 ];
  } ''
    mkdir -p $out
    python3 ${../../../scripts/generate-dirac.py} $out
  '';

  # F-581 (Arch 7c602b64 + 627ba451, AE fbbbd4ba D4): the shipped
  # coefficients. dirac.wav (HP/IEM identity), zero.wav (a channel with no
  # speaker) and the AE-reviewed boot-venue set, byte-identical to the repo.
  shippedCoeffs = pkgs.runCommand "mugge-coeffs-shipped" { } ''
    mkdir -p $out/reviewed
    cp ${../../../configs/coeffs/dirac.wav} $out/dirac.wav
    cp ${../../../configs/coeffs/zero.wav} $out/zero.wav
    for f in combined_left_hp combined_right_hp combined_sub1_lp combined_sub2_lp; do
      cp ${../../../configs/coeffs/markaudio-ultimax-200hz}/$f.wav $out/reviewed/$f.wav
    done
  '';
  coeffs = config.mugge.coeffs;
  # Limiter guard G2 (Arch d5131c54): the seed's per-channel f_max = the one
  # the conf's th was computed from (the seed IS the record's FIR set).
  limiterRecord = builtins.fromJSON (builtins.readFile ../../../configs/pipewire/limiter-record.json);
  seedFmaxJson = builtins.toJSON (lib.mapAttrs (_: e: e.f_max_hz) limiterRecord.slots);
  coeffNames = [ "combined_left_hp.wav" "combined_right_hp.wav" "combined_sub1_lp.wav" "combined_sub2_lp.wav" "dirac.wav" ];

  # F-581 D4 + the guard snapshot: before PipeWire starts, (1) seed g1 from
  # the reviewed set if there is no `current` yet (never a dirac on the
  # speakers), (2) record which generation PipeWire loads. A failure stops
  # PipeWire from starting (fail closed: no audio rather than wrong filters).
  coeffsPrepare = pkgs.writeShellApplication {
    name = "mugge-coeffs-prepare";
    runtimeInputs = [ pkgs.coreutils ];
    text = ''
      dir=${coeffs.dir}
      if [ ! -L "$dir/current" ]; then
        n=1
        for g in "$dir"/g[0-9]*; do
          [ -d "$g" ] || continue
          k=''${g##*/g}
          case $k in *[!0-9]*) continue ;; esac
          if [ "$k" -ge "$n" ]; then n=$((k + 1)); fi
        done
        tmp="$dir/.new.seed.$$"
        rm -rf "$tmp"; mkdir -p "$tmp"
        for f in combined_left_hp combined_right_hp combined_sub1_lp combined_sub2_lp; do
          cp ${shippedCoeffs}/reviewed/$f.wav "$tmp/$f.wav"
        done
        cp ${shippedCoeffs}/dirac.wav "$tmp/dirac.wav"
        (cd "$tmp" && sha256sum ${lib.concatStringsSep " " coeffNames} > SHA256SUMS)
        printf '{"generation": "g%s", "source": "seed (AE-reviewed set, F-581 D4)", "profile": "2way-200hz-markaudio-ultimax", "timestamp": null, "speakers": {}, "f_max_hz": ${seedFmaxJson}}\n' "$n" > "$tmp/meta.json"
        chmod 0444 "$tmp"/*
        sync
        mv -T "$tmp" "$dir/g$n"
        ln -sfn "g$n" "$dir/.current.seed.$$"
        mv -T "$dir/.current.seed.$$" "$dir/current"
        sync
        echo "mugge-coeffs-prepare: seeded g$n from the reviewed set"
      fi
      gen=$(basename "$(readlink -f "$dir/current")")
      for f in ${lib.concatStringsSep " " coeffNames}; do
        [ -f "$dir/$gen/$f" ] || { echo "mugge-coeffs-prepare: $gen lacks $f" >&2; exit 1; }
      done
      printf '%s\n' "$gen" > "''${XDG_RUNTIME_DIR:?}/mugge-coeffs-loaded"
      echo "mugge-coeffs-prepare: PipeWire loads $gen"
    '';
  };

  # Build a derivation containing all PipeWire config fragments.
  # NixOS merges configPackages into /etc/pipewire/pipewire.conf.d/.
  pipewireConfigs = pkgs.runCommand "pi4audio-pipewire-configs" { } ''
    # PipeWire main config fragments
    mkdir -p $out/share/pipewire/pipewire.conf.d
    # F-358: module-rt args override (no nice step, no RTKit). Copied
    # under its plain name; a store-path copy keeps the hash prefix.
    cp ${../../../configs/pipewire/05-rt-direct.conf} $out/share/pipewire/pipewire.conf.d/05-rt-direct.conf
    cp ${../../../configs/pipewire/10-audio-settings.conf} $out/share/pipewire/pipewire.conf.d/10-audio-settings.conf
    # F-295: 20-usbstreamer.conf (ada8200-in capture adapter) NOT deployed.
    # PipeWire promotes the node to driver=true at runtime despite config
    # saying false, adding a dormant driver node to the graph. Live mode
    # will re-enable this via GraphManager when mic input is needed.
    # D-087: the Pi 5's adapter is IRQ mode (disable-tsched, 256 x 2); the
    # Pi 4 keeps the timer-mode adapter (1024 x 4). One file per board, the
    # same deployed name and node.name (Architect).
    cp ${if config.mugge.board.name == "pi5"
          then ../../../configs/pipewire/21-usbstreamer-playback-irq.conf
          else ../../../configs/pipewire/21-usbstreamer-playback.conf} $out/share/pipewire/pipewire.conf.d/21-usbstreamer-playback.conf
    # F-551: null sink, the top-priority default sink (never the USBStreamer).
    cp ${../../../configs/pipewire/22-mugge-null-default.conf} $out/share/pipewire/pipewire.conf.d/22-mugge-null-default.conf
    # D-040: 25-loopback-8ch.conf REMOVED — CamillaDSP abandoned, no ALSA
    # Loopback needed.  PW filter-chain convolver handles all DSP natively.
    cp ${../../../configs/pipewire/30-filter-chain-convolver.conf} $out/share/pipewire/pipewire.conf.d/30-filter-chain-convolver.conf

    # JACK config fragment (separate conf.d directory)
    mkdir -p $out/share/pipewire/jack.conf.d
    cp ${../../../configs/pipewire/80-jack-no-autoconnect.conf} $out/share/pipewire/jack.conf.d/80-jack-no-autoconnect.conf

    # Client library fragment (every PipeWire client): D-087, native Mixxx
    # (a pw_filter) is never a driver.
    mkdir -p $out/share/pipewire/client.conf.d
    cp ${../../../configs/pipewire/85-mugge-mixxx-never-driver.conf} $out/share/pipewire/client.conf.d/85-mugge-mixxx-never-driver.conf
    # F-636 (c3): signal-gen's playback + measurement capture streams too.
    cp ${../../../configs/pipewire/86-mugge-signal-gen-never-driver.conf} $out/share/pipewire/client.conf.d/86-mugge-signal-gen-never-driver.conf
  '';
in
{
  options.mugge.coeffs = {
    dir = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/mugge/coeffs";
      readOnly = true;
      description = "F-581: the coefficient generations; the convolver reads <dir>/current/.";
    };
    loadedMarker = lib.mkOption {
      type = lib.types.str;
      default = "%t/mugge-coeffs-loaded";
      readOnly = true;
      description = "F-581: the generation PipeWire loaded as a unit specifier; the prepare script writes $XDG_RUNTIME_DIR/mugge-coeffs-loaded.";
    };
    outputDir = lib.mkOption {
      type = lib.types.str;
      default = "/var/lib/mugge/rc/output";
      readOnly = true;
      description = "F-581 D1: the filter generator's writable output dir.";
    };
    shippedDir = lib.mkOption {
      type = lib.types.package;
      default = shippedCoeffs;
      readOnly = true;
      description = "F-581: dirac.wav, zero.wav and reviewed/ (the AE-reviewed seed set).";
    };
    prepare = lib.mkOption {
      type = lib.types.package;
      default = coeffsPrepare;
      readOnly = true;
      description = "F-581: the seed + loaded-generation snapshot run before PipeWire.";
    };
  };

  config = {
  # PipeWire audio server
  services.pipewire = {
    enable = true;
    alsa.enable = true;
    alsa.support32Bit = false;  # aarch64 only
    pulse.enable = true;
    # No jack.enable (deprecated on 26.11): it only set a global
    # LD_LIBRARY_PATH to PipeWire's libjack. JACK clients run under the
    # pw-jack wrapper instead (mixxx.service; Reaper by hand), added to the
    # system path below. jack.conf.d fragments still come from configPackages.

    configPackages = [ pipewireConfigs ];
    # Limiter r4: the filter-chain loads the LSP limiters (LV2); the module
    # builds LV2_PATH for the pipewire unit from this. The stock package
    # (cached on cache.nixos.org); the conf uses limiter_mono/_stereo only.
    extraLv2Packages = [ pkgs.lsp-plugins ];
  };

  # F-020 workaround: Force PipeWire to SCHED_FIFO/88 via systemd.
  # PipeWire's RT module fails to self-promote on PREEMPT_RT kernels.
  # systemd sets the scheduling policy at exec time, before PipeWire starts.
  #
  # F-291 fix: The base PipeWire unit has multiple hardening directives that
  # each independently force NoNewPrivileges=yes at the kernel level:
  #   - SystemCallFilter=@system-service  (seccomp → NNP)
  #   - SystemCallArchitectures=native    (seccomp → NNP)
  #   - LockPersonality=yes               (implies NNP)
  #   - MemoryDenyWriteExecute=yes         (implies NNP)
  # ALL of these must be cleared for CPUSchedulingPolicy=fifo to take effect.
  # Acceptable for PipeWire — a trusted, upstream audio daemon on a
  # single-user workstation already granted SCHED_FIFO/88 and unlimited memlock.
  systemd.user.services.pipewire = {
    serviceConfig = {
      # F-581: seed the coefficients if needed, record the loaded generation.
      ExecStartPre = [ (lib.getExe coeffsPrepare) ];
      NoNewPrivileges = false;
      SystemCallFilter = lib.mkForce [""];
      SystemCallArchitectures = lib.mkForce "";
      LockPersonality = false;
      MemoryDenyWriteExecute = false;
      # F-549 cleanup: the Pi 5 drops this whole-process override, so
      # PipeWire's main thread is SCHED_OTHER and only module-rt's data
      # loop runs at FIFO 88. The Pi 4 keeps it until verified there.
      CPUSchedulingPolicy = lib.mkIf (config.mugge.board.name != "pi5") "fifo";
      CPUSchedulingPriority = lib.mkIf (config.mugge.board.name != "pi5") 88;
    };
  };

  # rtkit: unused since F-358 (PipeWire promotes its data loop directly). On
  # the Pi 5 it is off (Architect legacy table 9bfe4c15): an unowned RR-99
  # daemon; WirePlumber's own data loop then stays SCHED_OTHER (not in the
  # audio cycle). The Pi 4 keeps it until verified there.
  security.rtkit.enable = config.mugge.board.name != "pi5";

  # RT limits for the audio user (ela).
  security.pam.loginLimits = [
    { domain = "ela"; type = "-"; item = "rtprio";  value = "95"; }
    { domain = "ela"; type = "-"; item = "memlock"; value = "unlimited"; }
  ];

  # FIR coefficient directory and default Dirac impulse WAVs.
  # 'd' creates the directory; 'C' copies Dirac defaults only when no file
  # exists yet — venue-specific coefficients placed by the measurement
  # pipeline are never overwritten.
  systemd.tmpfiles.rules = [
    "d /etc/pi4audio/coeffs 0755 root root - -"
    "C /etc/pi4audio/coeffs/dirac.wav              0644 root root - ${diracCoeffs}/dirac.wav"
    "C /etc/pi4audio/coeffs/combined_left_hp.wav   0644 root root - ${diracCoeffs}/combined_left_hp.wav"
    "C /etc/pi4audio/coeffs/combined_right_hp.wav  0644 root root - ${diracCoeffs}/combined_right_hp.wav"
    "C /etc/pi4audio/coeffs/combined_sub1_lp.wav   0644 root root - ${diracCoeffs}/combined_sub1_lp.wav"
    "C /etc/pi4audio/coeffs/combined_sub2_lp.wav   0644 root root - ${diracCoeffs}/combined_sub2_lp.wav"
    # F-581: ela-owned (the web UI writes generations and its output).
    "d ${coeffs.dir} 0755 ela users - -"
    "d /var/lib/mugge/rc 0755 ela users - -"
    "d ${coeffs.outputDir} 0750 ela users - -"
  ];

  # pw-jack lives in PipeWire's "jack" output, which nothing put on the
  # system path before (jack.enable only added the libs).
  environment.systemPackages = [ config.services.pipewire.package.jack ];
  };
}
