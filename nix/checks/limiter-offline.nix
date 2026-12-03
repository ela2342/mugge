# limiter-offline — the per-speaker limiters, offline (AE limiter r4, Q2 as ruled).
#
# lv2host (scripts/limiter/lv2host.c, a direct offline LV2 host on lilv, no
# PipeWire daemon; it provides urid:map like PipeWire's filter-chain, which
# lilv's lv2apply does not: LSP crashed there, CI 46209646631) runs the stock
# lsp-plugins of this nixpkgs (the same package the Pi's PipeWire gets) with
# exactly the settings in limiter-record.json:
# +6 dBFS sine/kick at gain 0 dB -> output peak <= the ceiling; the venue
# gain with <= 0 dBFS input -> gain reduction 0; out_latency 96 and the same
# impulse sample on all 4 (F-627); NaN/+-Inf in -> exactly 0 out, no gain
# reduction after (Arch 7d6aaf8d, catches an lsp bump). The conf wiring itself is
# board-guard's (conf = record) and the on-Pi readback's.
{ pkgs }:
pkgs.runCommandCC "limiter-offline" {
  nativeBuildInputs = [
    pkgs.pkg-config
    (pkgs.python3.withPackages (p: [ p.numpy p.soundfile p.pyyaml ]))
  ];
  buildInputs = [ pkgs.lilv pkgs.libsndfile pkgs.lv2 ];
  LV2_PATH = "${pkgs.lsp-plugins}/lib/lv2";
} ''
  $CC -O2 -Wall -Werror -o lv2host ${../../scripts/limiter/lv2host.c} \
    $(pkg-config --cflags --libs lilv-0 sndfile) -lm
  export LV2HOST="$PWD/lv2host"
  # Arch A3: the machine and the CPU features (they pick lsp-dsp-lib's variant).
  echo "INFO machine $(uname -m)"
  grep -m1 -E '^(flags|Features)' /proc/cpuinfo | sed 's/^/INFO cpu /' || true
  python3 ${../../scripts/limiter/offline_check.py} \
    ${../../configs/pipewire/limiter-record.json} \
    ${../../configs/venues/home-lab-chn50p-ultimax-knobs-up.yml} \
    "$TMPDIR/work" | tee "$TMPDIR/log"
  grep -q '^OK$' "$TMPDIR/log"
  cp "$TMPDIR/log" $out
''
