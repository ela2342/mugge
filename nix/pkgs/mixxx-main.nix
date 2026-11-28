# mixxx-main.nix — Mixxx main branch with the native PipeWire backend (WS-B)
#
# Owner decision 2026-11-28: Mixxx moves to a pinned main-branch build with
# the native PipeWire backend (GSoC 2026; merged in main via PR #16590 and
# follow-ups). Research: worker-6 460547da (read at mixxx fae4009a):
#   - CMake: default_option(PIPEWIRE ...) on libpipewire-0.3 (pkg-config);
#   - run time: mixxx.cfg [App] pipewire 1; [App] pipewire_patchbay_sync 1
#     stops Mixxx creating its own (lingering) links, so GM routes alone
#     (Architect A1, AE B2: a managed key, pinned by the drift check);
#   - main pins libdjinterop 0.27.1 EXACT and else downloads it; nixpkgs has
#     0.26.1, so Engine Prime export is off (not needed here);
#   - QML off keeps the classic widget skins; main needs Qt ShaderTools.
# Not referenced yet: dj-autostart.nix switches to it after #88 (US-183)
# merges into WS-B. The source hash is filled at the first fetch (the Mac
# disk hold: no large fetch until the kernel builds off the Mac).
{ lib, mixxx, fetchFromGitHub, pipewire, kdePackages, glib }:

mixxx.overrideAttrs (old: {
  version = "2.7.0-alpha-unstable-2026-11-28";
  src = fetchFromGitHub {
    owner = "mixxxdj";
    repo = "mixxx";
    rev = "fae4009a0ba0762db4a54dc02e6e885331a76999";
    hash = lib.fakeHash;
  };
  # nixpkgs' 2.5.x postPatch (a libdjinterop version substitution) does not
  # apply to main.
  postPatch = "";
  buildInputs = old.buildInputs ++ [ pipewire kdePackages.qtshadertools glib ];
  cmakeFlags = old.cmakeFlags ++ [
    "-DPIPEWIRE=ON"
    "-DENGINEPRIME=OFF"
    "-DQML=OFF"
  ];
})
