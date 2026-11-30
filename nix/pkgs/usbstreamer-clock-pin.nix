# usbstreamer-clock-pin.nix — F-574 (Arch; D-087): pin the USBStreamer clock
# selector to its INTERNAL clock before PipeWire opens the device.
#
# D-087: the USBStreamer crystal is the clock master; the ADA8200 is on ADAT
# sync and slaves to it. The selector is a writable ALSA control
# ('USBStreamer Clock Selector Clock Source': 'USBStreamer Internal Clock' /
# 'USBStreamer ADAT Clock'). On ADAT, with the ADA8200 also on ADAT sync,
# there is no clock master.
#
# Runs as PipeWire's ExecStartPre (user ela, audio group: the control node is
# GROUP=audio MODE=0660, configs/udev/90-usbstreamer-lockout.rules), so it
# runs before every PipeWire start, when no stream is open.
#   - no USBStreamer card: nothing to pin, exit 0 (PipeWire still starts)
#   - already Internal: no write
#   - otherwise: one write, then a read-back
#   - control or item missing, or the read-back is not Internal: exit 1
#     (fail-closed: PipeWire does not start; the journal names the reason)
#
# One script text for the Pi and for checks.f574-usbstreamer-clock, which
# runs it with a stub amixer and a fake /proc/asound.
{ writeShellScript, amixer, gnugrep, gnused, coreutils, asound ? "/proc/asound" }:

writeShellScript "usbstreamer-clock-pin" ''
  set -euo pipefail
  PATH=${coreutils}/bin:${gnugrep}/bin:${gnused}/bin
  card=USBStreamer
  ctl='USBStreamer Clock Selector Clock Source'
  want='USBStreamer Internal Clock'

  if ! grep -qxs "$card" ${asound}/card*/id; then
    echo "F-574: no $card card, nothing to pin"
    exit 0
  fi

  read_ctl() {
    ${amixer} -c "$card" cget name="$ctl" 2>&1 || {
      echo "F-574: FAIL: cannot read '$ctl' on $card" >&2; exit 1; }
  }
  out=$(read_ctl)
  idx=$(printf '%s\n' "$out" | sed -n "s/^ *; Item #\([0-9][0-9]*\) '$want'\$/\1/p")
  [ -n "$idx" ] || { echo "F-574: FAIL: no item '$want' in '$ctl'" >&2; printf '%s\n' "$out" >&2; exit 1; }
  cur=$(printf '%s\n' "$out" | sed -n 's/^ *: values=\([0-9][0-9]*\)$/\1/p')
  [ -n "$cur" ] || { echo "F-574: FAIL: no value for '$ctl'" >&2; printf '%s\n' "$out" >&2; exit 1; }

  if [ "$cur" = "$idx" ]; then
    echo "F-574: $card clock selector already Internal (item $idx)"
    exit 0
  fi
  echo "F-574: $card clock selector is item $cur, setting '$want' (item $idx)"
  ${amixer} -c "$card" cset name="$ctl" "$idx" >/dev/null 2>&1 || {
    echo "F-574: FAIL: cannot set '$ctl'" >&2; exit 1; }
  got=$(read_ctl | sed -n 's/^ *: values=\([0-9][0-9]*\)$/\1/p')
  [ "$got" = "$idx" ] || { echo "F-574: FAIL: read-back is item '$got', not $idx (Internal)" >&2; exit 1; }
  echo "F-574: $card clock selector set to Internal, read back OK"
''
