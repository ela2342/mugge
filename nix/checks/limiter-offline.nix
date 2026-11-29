# limiter-offline — the per-speaker limiters, offline (AE limiter r4, Q2 as ruled).
#
# lilv's lv2apply (a direct offline LV2 host, no PipeWire daemon) runs the
# stock lsp-plugins of this nixpkgs (the same package the Pi's PipeWire gets
# through LV2_PATH) with exactly the settings in limiter-record.json:
# +6 dBFS sine/kick at gain 0 dB -> output peak <= the ceiling; the venue
# gain with <= 0 dBFS input -> gain reduction 0. The conf wiring itself is
# board-guard's (conf = record) and the on-Pi readback's.
{ pkgs }:
pkgs.runCommand "limiter-offline" {
  nativeBuildInputs = [
    pkgs.lilv
    (pkgs.python3.withPackages (p: [ p.numpy p.soundfile p.pyyaml ]))
  ];
  LV2_PATH = "${pkgs.lsp-plugins}/lib/lv2";
} ''
  python3 ${../../scripts/limiter/offline_check.py} \
    ${../../configs/pipewire/limiter-record.json} \
    ${../../configs/venues/home-lab-chn50p-ultimax-knobs-up.yml} \
    "$TMPDIR/work" | tee "$TMPDIR/log"
  grep -q '^OK$' "$TMPDIR/log"
  cp "$TMPDIR/log" $out
''
