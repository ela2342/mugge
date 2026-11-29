# mixxx-main.nix — Mixxx main branch with the native PipeWire backend (WS-B)
#
# Owner decision 2026-11-28: Mixxx moves to a pinned main-branch build with
# the native PipeWire backend (GSoC 2026; merged in main via PR #16590 and
# follow-ups). Research: worker-6 460547da (read at mixxx fae4009a):
#   - CMake: default_option(PIPEWIRE ...) on libpipewire-0.3 (pkg-config);
#   - run time: the managed mixxx.cfg keys in
#     configs/mixxx/mixxx-managed-pipewire.cfg ([App] pipewire 1,
#     pipewire_patchbay_sync 1, ...);
#   - main pins libdjinterop 0.27.1 EXACT and else downloads it; nixpkgs has
#     0.26.1, so Engine Prime export is off (not needed here);
#   - QML off keeps the classic widget skins; main needs Qt ShaderTools.
# Called from dj-autostart.nix with the system's PipeWire
# (services.pipewire.package: 1.6.2 on WS-A, the 1.6.12 pin on WS-B), so
# client and server match.
{ mixxx, fetchFromGitHub, pipewire, kdePackages, glib }:

let
  noCheck = p: p.overrideAttrs { doCheck = false; };
in
mixxx.overrideAttrs (old: {
  version = "2.7.0-alpha-unstable-2026-11-28";
  src = fetchFromGitHub {
    owner = "mixxxdj";
    repo = "mixxx";
    rev = "fae4009a0ba0762db4a54dc02e6e885331a76999";
    # nix store prefetch-file --unpack of the GitHub archive and nix flake
    # prefetch github:mixxxdj/mixxx/<rev> agree (worker-6, 2026-11-28).
    hash = "sha256-ASMcsMwPUJFfqWiSJMwMb/2kd2LEQkTsD1gAYFuFaTM=";
  };
  # nixpkgs' 2.5.x postPatch (a libdjinterop version substitution) does not
  # apply to main.
  postPatch = "";
  # F-595 + F-584 (worker-6 a47182a5, Architect confirmed): (1) the RT
  # callback takes the PipeWire thread-loop lock for
  # pw_filter_update_properties only when a quantum/rate is forced (it
  # deadlocked at startup when the graph quantum != 1024); (2) no qDebug from
  # the RT callback; (3) [App] pipewire selects the backend without
  # --developer.
  patches = (old.patches or [ ]) ++ [ ./patches/mixxx-main-f595-f584.patch ];
  # 1c-native run 46188232073: nixos-25.11 (812b3986) has no aarch64 libsecret
  # in cache.nixos.org (out and dev 404), so the runner rebuilt it, and its own
  # D-Bus timing test (test-collection, SIGTRAP: "recipient disconnected
  # without replying") failed. Mixxx's own libsecret is built without its test
  # suite (which also drops gjs, a check-only input). Scoped to Mixxx's
  # buildInputs only; everything else keeps the stock libsecret.
  # F-554: with PipeWire 1.6.12 the runner also rebuilds the libsecret of
  # Mixxx's qtkeychain (PR #97 CI 46289296475, the same test-collection
  # SIGTRAP), so qtkeychain gets the same no-check libsecret (the same drv as
  # Mixxx's own).
  buildInputs = map
    (p: if (p.pname or "") == "libsecret" then noCheck p
        else if (p.pname or "") == "qtkeychain" then p.override (a: { libsecret = noCheck a.libsecret; })
        else p)
    old.buildInputs
    ++ [ pipewire kdePackages.qtshadertools glib ];
  cmakeFlags = old.cmakeFlags ++ [
    "-DPIPEWIRE=ON"
    "-DENGINEPRIME=OFF"
    "-DQML=OFF"
  ];
  passthru = (old.passthru or { }) // {
    # VersionStore::version() of this build: CMake project VERSION 2.7.0 +
    # MIXXX_VERSION_PRERELEASE "alpha" (CMakeLists.txt l.580-582, 3212-3215).
    # The managed [Config] Version must equal it (no upgrade path).
    mixxxVersion = "2.7.0-alpha";
  };
})
