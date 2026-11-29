# mixxx-upstream-exact.nix — SCRATCH (branch scratch/mixxx-upstream-pi only,
# never for main): Mixxx main fae4009a with EXACTLY the two patches prepared
# for the upstream Mixxx PR (upstream kit r7: the RT-callback lock fix + no
# logging in the RT callback), and nothing of our downstream patch set. For a
# Pi test generation that counts warm Mixxx starts on the submitted code.
# Without our F-584 change the PipeWire backend still needs --developer
# (dj-autostart.nix passes it on this branch).
{ mixxx-main }:

mixxx-main.overrideAttrs (old: {
  pname = "mixxx-upstream-exact";
  patches = [
    ./mixxx-upstream-exact/0001-pipewire-no-thread-loop-lock-in-rt-callback.patch
    ./mixxx-upstream-exact/0002-pipewire-no-logging-in-rt-callback.patch
  ];
})
