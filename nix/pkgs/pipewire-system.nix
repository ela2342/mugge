# F-554: the PipeWire the Pi runs, built from the base nixpkgs' build deps (nixos-26.11 on WS-B) with
# the 1.6.12 source and recipe of `recipe` (flake.nix mkPipewire: the base's
# recipe under the audio-pins.nix source pin), plus the US-112 convolver-
# reload patch and the F-626 NaN -> 0 patch. One definition for the NixOS overlay (configuration.nix) and
# for the Rust services that link libpipewire (flake.nix rustPwArgs, WS-B
# d4c8fd31), so client and daemon are the same build.
# D-019: Bluetooth fully disabled (kernel BT=n, dtoverlay=disable-bt).
# US-119: libcamera not needed (audio workstation, no camera).
{ lib, base, recipe }:
(base.override {
  bluezSupport = false;
}).overrideAttrs (oldAttrs: {
  version = recipe.version;
  src = recipe.src;
  # Replace mesonFlags entirely with the recipe's (the 1.6 option names, e.g.
  # -Dlibsystemd), plus libcamera off.
  mesonFlags = recipe.mesonFlags ++ [
    (lib.mesonEnable "libcamera" false)
  ];
  patches = recipe.patches ++ [
    ../patches/pipewire-convolver-reload.patch
    # F-626 (AE (b)): a NaN sample becomes 0 at the f32 -> int output
    # conversion instead of negative full scale (FTOI in fmt-ops.h).
    ../patches/pipewire-ftoi-nan.patch
  ];
})
