# pipewire.nix — PipeWire audio stack for the Pi 4 Audio Workstation
#
# Enables PipeWire with ALSA, PulseAudio compat, and JACK bridge.
# Deploys all PipeWire config fragments from configs/pipewire/.
# F-020 workaround (SCHED_FIFO/88 via systemd override): Pi 4 only. On the
# Pi 5, module-rt direct (05-rt-direct.conf, F-358) puts only the data loop at
# FIFO 88; the main thread stays SCHED_OTHER (F-549 cleanup).
# Creates /etc/pi4audio/coeffs/ for FIR filter WAV files.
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
  '';
in
{
  # PipeWire audio server
  services.pipewire = {
    enable = true;
    alsa.enable = true;
    alsa.support32Bit = false;  # aarch64 only
    pulse.enable = true;
    jack.enable = true;

    configPackages = [ pipewireConfigs ];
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
  ];
}
