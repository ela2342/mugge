# pipewire-ftoi-nan — the non-finite patches in nix/patches/pipewire-ftoi-nan.patch
# (F-626 FTOI, F-632 clamp; AE r2 cdbe66bb: NaN AND +-Inf -> exactly 0; Arch
# 011d20a6: a bit test, because audioconvert builds fmt-ops-c.c with -Ofast).
#
# 1. The BUILT plugins (AE condition): scripts/pipewire/so_nonfinite_check.c
#    loads the installed libspa-audioconvert.so (F32 DSP -> S32, the device /
#    pw-record path) and the filter-graph builtin .so ("clamp") of each
#    patched PipeWire, i.e. the binaries at their production flags, and feeds
#    NaN / +-Inf / finite values: every non-finite one must come out as
#    exactly 0. Negative control: the same against the stock (unpatched)
#    pkgs.pipewire must FAIL on values (exit 1), never on setup (exit 2).
# 2. The source tests, at -O2 AND -Ofast (the production flag of fmt-ops-c.c):
#    FTOI via test_ftoi_nan.c, clamp_run extracted verbatim via
#    test_clamp_nan.c; patched must pass, the source without this patch must FAIL.
{ pkgs, pwSrc, patched, stock }:
# patched: { name = package; ... } of PipeWire builds that carry the patch
# (the Pi's services.pipewire.package, local-demo's pipewire-patched).
let lib = pkgs.lib; in
pkgs.runCommandCC "pipewire-ftoi-nan" { } ''
  set -euo pipefail
  log() { echo "$*" | tee -a log; }
  touch log

  # -- 1. the built plugins --------------------------------------------------
  build_so_check() {  # $1 = out name, $2 = spa include dir, $3 = filter-graph header dir or ""
    if [ -n "$3" ]; then
      $CC -std=gnu11 -O2 -DWITH_FGA -I"$2" -I"$3" -o "$1" ${../../scripts/pipewire/so_nonfinite_check.c} -ldl -lm
    else
      $CC -std=gnu11 -O2 -I"$2" -o "$1" ${../../scripts/pipewire/so_nonfinite_check.c} -ldl -lm
    fi
  }
  so_of() {  # $1 = package, $2 = audioconvert|clamp
    case "$2" in
      audioconvert) echo "$1/lib/spa-0.2/audioconvert/libspa-audioconvert.so" ;;
      clamp) echo "$1/lib/spa-0.2/filter-graph/libspa-filter-graph-plugin-builtin.so" ;;
    esac
  }
  build_so_check so-check-patched ${pwSrc}/spa/include ${pwSrc}/spa/plugins/filter-graph
  ${lib.concatStrings (lib.mapAttrsToList (name: pkg: ''
    for t in audioconvert clamp; do
      so=$(so_of ${pkg} $t)
      [ -f "$so" ] || { echo "missing $so" >&2; exit 1; }
      log "== built $t, ${name} (${pkg.version}): $so"
      ./so-check-patched $t "$so" | tee -a log
    done
  '') patched)}

  # Negative control: stock pkgs.pipewire, built against its own headers.
  stocksrc=${stock.src}
  fga=""
  [ -f $stocksrc/spa/plugins/filter-graph/audio-plugin.h ] && fga=$stocksrc/spa/plugins/filter-graph
  build_so_check so-check-stock ${stock.dev}/include/spa-0.2 "$fga"
  for t in audioconvert clamp; do
    so=$(so_of ${stock} $t)
    if [ "$t" = clamp ] && { [ -z "$fga" ] || [ ! -f "$so" ]; }; then
      log "stock ${stock.version} clamp: N/A (no filter-graph builtin plugin in this version)"
      continue
    fi
    rc=0; ./so-check-stock $t "$so" > neg-$t.log 2>&1 || rc=$?
    if [ $rc -eq 0 ]; then
      echo "stock $t passed: the check does not catch the bug" >&2; cat neg-$t.log >&2; exit 1
    elif [ $rc -ne 1 ] || ! grep -q '^FAIL value' neg-$t.log; then
      echo "stock $t: a setup failure (rc $rc), not a result" >&2; cat neg-$t.log >&2; exit 1
    fi
    log "stock ${stock.version} $t (negative control): $(grep -c '^FAIL value' neg-$t.log) FAIL values, as expected"
  done

  # -- 2. the source tests, -O2 and -Ofast ----------------------------------
  cp -r ${pwSrc} src
  chmod -R u+w src
  (cd src && patch -p1 --no-backup-if-mismatch < ${../patches/pipewire-convolver-reload.patch})
  cp -r src unpatched
  (cd src && patch -p1 --no-backup-if-mismatch < ${../patches/pipewire-ftoi-nan.patch})
  for v in src unpatched; do
    mkdir -p inc-$v
    awk '/^static void clamp_run\(/,/^}/' $v/spa/plugins/filter-graph/plugin_builtin.c > inc-$v/clamp_run.inc
    grep -q '^}' inc-$v/clamp_run.inc || { echo "clamp_run not found in $v" >&2; exit 1; }
    for o in O2 Ofast; do
      $CC -std=gnu11 -$o -I$v/spa/include -I$v/spa/plugins/audioconvert \
        -o ftoi-$o-$v ${../../scripts/pipewire/test_ftoi_nan.c} -lm
      $CC -std=gnu11 -$o -Iinc-$v -I$v/spa/include \
        -o clamp-$o-$v ${../../scripts/pipewire/test_clamp_nan.c} -lm
    done
  done
  for t in ftoi clamp; do
    for o in O2 Ofast; do
      log "== $t -$o (patched source)"
      ./$t-$o-src | tee -a log
      if ./$t-$o-unpatched > $t-$o-neg.log; then
        echo "$t -$o: the unpatched source passed: the test does not catch the bug" >&2
        cat $t-$o-neg.log >&2
        exit 1
      fi
      log "$t -$o unpatched (negative control): $(grep -c FAIL $t-$o-neg.log) FAIL lines, as expected"
    done
  done
  cp log $out
''
