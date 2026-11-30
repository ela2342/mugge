# usbstreamer-clock-pin.nix — F-574 (Arch; AE; D-087): the USBStreamer clock
# selector is pinned to its INTERNAL clock once per boot.
#
# D-087: the USBStreamer crystal is the clock master; the ADA8200 is on ADAT
# sync and slaves to it. The selector is a writable ALSA control
# ('USBStreamer Clock Selector Clock Source': 'USBStreamer Internal Clock' /
# 'USBStreamer ADAT Clock'). On ADAT, with the ADA8200 also on ADAT sync,
# there is no clock master.
#
# Started by udev on every add of the USBStreamer card (ruling, team-lead
# from Arch + AE):
#   - the FIRST add of a boot (no marker in ${marker}): write Internal if it
#     is not already Internal, then read back. Only while the playback PCM
#     is closed: a switch under a running stream is the USBStreamer
#     transient risk (AE), so with the PCM open it only reads back.
#   - any LATER add (a replug): read back only, never a write.
#   - a read-back that is not Internal, a missing control or item: exit 1
#     (the unit fails visibly; it does not block PipeWire). Amps-on waits
#     for a reboot (amps off) that pins it again.
#   - no USBStreamer card: exit 0.
#
# One script text for the Pi and for checks.f574-usbstreamer-clock, which
# runs it with a stub amixer, a fake /proc/asound and a temp marker dir.
{ writeShellScript, amixer, gnugrep, gnused, coreutils
, asound ? "/proc/asound", marker ? "/run/mugge-usbstreamer-clock" }:

writeShellScript "usbstreamer-clock-pin" ''
  set -euo pipefail
  PATH=${coreutils}/bin:${gnugrep}/bin:${gnused}/bin
  card=USBStreamer
  ctl='USBStreamer Clock Selector Clock Source'
  want='USBStreamer Internal Clock'
  mark=${marker}/first-add-done

  dir=""
  for c in ${asound}/card*; do
    if [ -r "$c/id" ] && [ "$(cat "$c/id")" = "$card" ]; then dir=$c; fi
  done
  if [ -z "$dir" ]; then
    echo "F-574: no $card card, nothing to do"
    exit 0
  fi

  read_ctl() {
    ${amixer} -c "$card" cget name="$ctl" 2>&1 || {
      echo "F-574: FAIL: cannot read '$ctl' on $card" >&2; exit 1; }
  }
  value_of() { sed -n 's/^ *: values=\([0-9][0-9]*\)$/\1/p'; }

  out=$(read_ctl)
  idx=$(printf '%s\n' "$out" | sed -n "s/^ *; Item #\([0-9][0-9]*\) '$want'\$/\1/p")
  [ -n "$idx" ] || { echo "F-574: FAIL: no item '$want' in '$ctl'" >&2; printf '%s\n' "$out" >&2; exit 1; }
  cur=$(printf '%s\n' "$out" | value_of)
  [ -n "$cur" ] || { echo "F-574: FAIL: no value for '$ctl'" >&2; printf '%s\n' "$out" >&2; exit 1; }

  first=1
  [ -e "$mark" ] && first=0
  mkdir -p ${marker}
  : > "$mark"

  pcm_open=0
  for s in "$dir"/pcm*p/sub*/status; do
    if [ -r "$s" ] && [ "$(cat "$s")" != closed ]; then pcm_open=1; fi
  done

  if [ "$cur" = "$idx" ]; then
    echo "F-574: $card clock selector reads Internal (item $idx)"
    exit 0
  fi
  if [ "$first" = 0 ]; then
    echo "F-574: FAIL: later add (replug): clock selector reads item $cur, not Internal ($idx); not written (read-back only). Reboot with the amps off to pin it." >&2
    exit 1
  fi
  if [ "$pcm_open" = 1 ]; then
    echo "F-574: FAIL: first add, but the playback PCM is open: clock selector reads item $cur, not Internal ($idx); not written under a stream." >&2
    exit 1
  fi
  echo "F-574: first add of this boot: clock selector is item $cur, setting '$want' (item $idx)"
  ${amixer} -c "$card" cset name="$ctl" "$idx" >/dev/null 2>&1 || {
    echo "F-574: FAIL: cannot set '$ctl'" >&2; exit 1; }
  got=$(read_ctl | value_of)
  [ "$got" = "$idx" ] || { echo "F-574: FAIL: read-back is item '$got', not $idx (Internal)" >&2; exit 1; }
  echo "F-574: $card clock selector set to Internal, read back OK"
''
