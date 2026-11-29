# mixxx-upstream-test.nix — SCRATCH (branch scratch/mixxx-upstream-test only):
# build Mixxx main fae4009a with the two UPSTREAM-format patches prepared for
# mixxxdj/mixxx (the PipeWire RT-callback lock fix + no logging in the RT
# callback) and run their unit tests. Not used by any NixOS configuration.
# Run by .github/workflows/mixxx-upstream-test.yml (workflow_dispatch, ARM).
#
# The patches replace mixxx-main's own patch list (our deployed patch also
# removes the --developer gate, which is not part of the upstream PR).
# CMake configure + build prove the CMake hook (target_sources(mixxx-test)
# inside if(PIPEWIRE), after mixxx-test exists); the check phase runs the 5
# new gtest cases (4 named cases + an exhaustive 16-row expected table) for
# the header-only helper src/soundio/pipewireforcedproperties.h.
{ mixxx-main }:

mixxx-main.overrideAttrs (old: {
  pname = "mixxx-upstream-test";
  patches = [
    ./mixxx-upstream-test/0001-pipewire-no-thread-loop-lock-in-rt-callback.patch
    ./mixxx-upstream-test/0002-pipewire-no-logging-in-rt-callback.patch
  ];
  cmakeFlags = old.cmakeFlags ++ [ "-DBUILD_TESTING=ON" ];
  doCheck = true;
  checkPhase = ''
    runHook preCheck
    set -o pipefail
    export HOME=$TMPDIR QT_QPA_PLATFORM=offscreen
    ./mixxx-test --gtest_filter='PipewireForcedPropertiesTest.*' 2>&1 | tee $TMPDIR/gtest.log
    grep -q '\[  PASSED  \] 5 tests' $TMPDIR/gtest.log
    runHook postCheck
  '';
  postInstall = (old.postInstall or "") + ''
    mkdir -p $out/share/mixxx-upstream-test
    cp $TMPDIR/gtest.log $out/share/mixxx-upstream-test/gtest.log
  '';
})
