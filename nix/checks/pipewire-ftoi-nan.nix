# pipewire-ftoi-nan — the NaN patches in nix/patches/pipewire-ftoi-nan.patch,
# tested on the SAME source the Pi builds, in the build's patch order
# (pipewire-convolver-reload.patch first):
#   F-626 (AE (b)): the f32 -> int output conversion (FTOI, fmt-ops.h) maps a
#     non-finite sample to 0, not to full scale; scripts/pipewire/test_ftoi_nan.c.
#   F-632 (Arch H1): the builtin clamp (clamp_run, plugin_builtin.c) maps a
#     non-finite sample to 0, not to a limit (a sustained DC offset with the gate
#     open); scripts/pipewire/test_clamp_nan.c on clamp_run extracted verbatim.
# In both (AE r2): NaN AND +-Inf -> exactly 0; finite values unchanged, finite
# overloads still clamp. Each test runs against
# the patched source (must pass) AND the source without this patch (must FAIL:
# the test really catches the bug).
{ pkgs, pwSrc }:
pkgs.runCommandCC "pipewire-ftoi-nan" { } ''
  cp -r ${pwSrc} src
  chmod -R u+w src
  (cd src && patch -p1 --no-backup-if-mismatch < ${../patches/pipewire-convolver-reload.patch})
  cp -r src unpatched
  (cd src && patch -p1 --no-backup-if-mismatch < ${../patches/pipewire-ftoi-nan.patch})
  for v in src unpatched; do
    $CC -std=gnu11 -O2 -I$v/spa/include -I$v/spa/plugins/audioconvert \
      -o ftoi-$v ${../../scripts/pipewire/test_ftoi_nan.c} -lm
    mkdir -p inc-$v
    awk '/^static void clamp_run\(/,/^}/' $v/spa/plugins/filter-graph/plugin_builtin.c > inc-$v/clamp_run.inc
    grep -q '^}' inc-$v/clamp_run.inc || { echo "clamp_run not found in $v" >&2; exit 1; }
    $CC -std=gnu11 -O2 -Iinc-$v -I$v/spa/include \
      -o clamp-$v ${../../scripts/pipewire/test_clamp_nan.c} -lm
  done
  for t in ftoi clamp; do
    echo "== $t (patched)" | tee -a log
    ./$t-src | tee -a log
    if ./$t-unpatched > $t-neg.log; then
      echo "$t: the unpatched source passed: the test does not catch the bug" >&2
      cat $t-neg.log >&2
      exit 1
    fi
    echo "$t unpatched (negative control): $(grep -c FAIL $t-neg.log) FAIL lines, as expected" | tee -a log
  done
  cp log $out
''
