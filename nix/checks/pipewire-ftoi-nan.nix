# pipewire-ftoi-nan — F-626 (AE (b)): PipeWire's f32 -> s32 output conversion
# maps a NaN sample to 0 (silence), not to negative full scale; +-Inf still
# clamp; normal values unchanged. scripts/pipewire/test_ftoi_nan.c is compiled
# against the patched fmt-ops.h (must pass) AND the unpatched one (must FAIL:
# the test really catches the bug), from the SAME source the Pi builds.
{ pkgs, pwSrc }:
pkgs.runCommandCC "pipewire-ftoi-nan" { } ''
  cp -r ${pwSrc} src
  chmod -R u+w src
  cp -r src unpatched
  (cd src && patch -p1 --no-backup-if-mismatch < ${../patches/pipewire-ftoi-nan.patch})
  for v in src unpatched; do
    $CC -std=gnu11 -O2 -I$v/spa/include -I$v/spa/plugins/audioconvert \
      -o t-$v ${../../scripts/pipewire/test_ftoi_nan.c} -lm
  done
  ./t-src | tee log
  if ./t-unpatched > neg.log; then
    echo "the unpatched conversion passed: the test does not catch the bug" >&2
    cat neg.log >&2
    exit 1
  fi
  echo "unpatched (negative control): $(grep -c FAIL neg.log) FAIL lines, as expected" | tee -a log
  cp log $out
''
