# configuration.nix — top-level NixOS configuration for the Pi 4 Audio Workstation
#
# Imports all board-independent modules. The board directory
# (boards/pi4 or boards/pi5) and the deployment method (repart-image.nix or
# disko.nix) are added at the flake level (US-163):
#   - nixosConfigurations.mugge: boards/pi4 + repart-image.nix for image builds
#   - nixosConfigurations.mugge-deploy: boards/pi4 + disko.nix for nixos-anywhere
#
# The nixos-hardware.nixosModules.raspberry-pi-4 import is handled
# at the flake level, not here.
#
# pi4audio-packages is passed via specialArgs from flake.nix — it contains
# the Nix-built packages for our custom Rust services (graph-manager,
# level-bridge, pcm-bridge, signal-gen).
{ config, lib, pkgs, pi4audio-packages, pwUnstablePkg, ... }:

{
  imports = [
    # Board-independent base: users, network, kernel, RT tuning, filesystems
    ./base.nix
    # Phase 2: PipeWire + audio stack
    ./audio/pipewire.nix
    ./audio/wireplumber.nix
    ./audio/udev.nix
    ./audio/usb-audio-irq-prio.nix  # F-549 FIX-1
    ./audio/usbstreamer-clock.nix   # F-574 clock selector -> Internal
    # Phase 4: Display + applications
    ./display.nix
    ./applications.nix
    # US-183: the Pi 5 starts Mixxx full-screen at boot (on for board pi5)
    ./dj-autostart.nix
    # Phase 3: Custom service modules
    ./services/graph-manager.nix
    ./services/level-bridge.nix
    ./services/pcm-bridge.nix
    ./services/signal-gen.nix
    ./services/web-ui.nix
    # Production defaults: enables all services with correct parameters
    ./production.nix
  ];

  # US-119: Trim Mesa and PipeWire closures for the Pi 4B audio workstation.
  # These overrides remove ~600+ MiB of unused dependencies from the SD image.
  nixpkgs.overlays = [(final: prev: {
    # Mesa: build only Pi 4 GPU drivers (V3D + VC4).
    # The default mesa enables ~17 gallium drivers and ~12 vulkan drivers,
    # pulling LLVM (~522 MiB) for llvmpipe/radeonsi shader compilation.
    # V3D and VC4 have their own compiler backends and do not use LLVM.
    # Restricting to Pi 4 drivers eliminates the LLVM runtime dependency.
    # D-022: hardware V3D GL is the only GPU path.
    mesa = (prev.mesa.override {
      galliumDrivers = [
        "v3d"       # Broadcom VC5 — Pi 4 3D rendering
        "vc4"       # Broadcom VC4 — Pi 0-3 compat + display
      ];
      vulkanDrivers = [
        "broadcom"  # V3D Vulkan (Pi 4)
      ];
      vulkanLayers = [];  # no debug layers on dedicated audio workstation
    }).overrideAttrs (oldAttrs: {
      # Disable features that auto-detect from buildInputs but require
      # drivers we've removed (r600/radeonsi/nouveau for VDPAU/VA-API)
      # or subsystems unused on the Pi 4 audio workstation.
      mesonFlags = (oldAttrs.mesonFlags or []) ++ [
        (prev.lib.mesonEnable "gallium-va" false)      # VA-API: no HW video decode needed
        (prev.lib.mesonEnable "intel-rt" false)        # Intel ray-tracing: not our HW
      ]
      # VDPAU (needs r600/radeonsi/nouveau): Mesa removed the gallium-vdpau
      # option, and 26.11's mesa 26.3 rejects it ("Unknown option", WS-B Pi
      # build 46294113393; mesa-26.3.1 meson.options has no vdpau option).
      ++ prev.lib.optional (prev.lib.versionOlder prev.mesa.version "26")
        (prev.lib.mesonEnable "gallium-vdpau" false);

      # Remove spirv2dxil output — the DirectX SPIR-V compiler needs
      # the d3d12 gallium driver which we don't build.  Nix fails if a
      # declared output path is empty.  opencl stays: Rusticl is built
      # unconditionally (no v3d backend, but the library exists).
      outputs = prev.lib.remove "spirv2dxil"
        (oldAttrs.outputs or [ "out" ]);

      # Replace postInstall to drop the spirv2dxil moveToOutput calls.
      # opencl and cross_tools are kept; moveToOutput silently skips
      # missing driver-specific binaries (asahi_clc, intel_clc, etc.).
      postInstall = ''
        moveToOutput bin/asahi_clc $cross_tools
        moveToOutput bin/intel_clc $cross_tools
        moveToOutput bin/mesa_clc $cross_tools
        moveToOutput bin/panfrost_compile $cross_tools
        moveToOutput bin/panfrost_texfeatures $cross_tools
        moveToOutput bin/panfrostdump $cross_tools
        moveToOutput bin/vtn_bindgen2 $cross_tools

        moveToOutput "lib/lib*OpenCL*" $opencl
        mkdir -p $opencl/etc/OpenCL/vendors/
        echo $opencl/lib/libRusticlOpenCL.so > $opencl/etc/OpenCL/vendors/rusticl.icd
      '';
    });
  })];

  # PipeWire 1.6.12 + WirePlumber 0.5.19 (US-128, F-554) for the SYSTEM
  # audio stack only, not as a global overlay: an overlay re-based every
  # package that links libpipewire (sdl3, ffmpeg, libadwaita, zenity, ...)
  # onto 1.6.12, a mass rebuild with nothing in any cache (PR #97 Pi build
  # 46292733882 failed in libadwaita's test suite). The desktop libraries keep
  # the cached stock PipeWire; the daemon, the Rust services (flake.nix
  # rustPwArgs, the same builder), Mixxx (dj-autostart.nix) and the tools on
  # GM's and the web UI's PATH use this one. libpipewire is ABI-stable across
  # 1.x, and the daemon is the one that matters.
  # PipeWire: source (audio-pins.nix) + recipe/patches from nixos-26.11
  # (pwUnstablePkg, flake.nix mkPipewire; the name is historical), build deps
  # from the base nixpkgs, plus the US-112 convolver-reload patch and the
  # F-626 NaN -> 0 patch (both in pipewire-system.nix). Bluetooth and
  # libcamera off.
  services.pipewire.package = import ../pkgs/pipewire-system.nix {
    inherit lib;
    base = pkgs.pipewire;
    recipe = pwUnstablePkg;
  };
  # WS-B: WirePlumber 0.5.19 is nixos-26.11's own package (the same version
  # and hash as audio-pins.nix), built against the PipeWire above.
  services.pipewire.wireplumber.package =
    pkgs.wireplumber.override { pipewire = config.services.pipewire.package; };

  # Allow specific unfree packages (Reaper DAW)
  nixpkgs.config.allowUnfreePredicate = pkg:
    builtins.elem (lib.getName pkg) [ "reaper" ];

  # Minimal packages — dedicated audio workstation, not a dev machine.
  # US-117: git removed (~54 MiB self, ~364 MiB closure savings).
  # Use `nix shell nixpkgs#git` if needed for maintenance.
  environment.systemPackages = with pkgs; [
    vim
    htop
  ];
}
