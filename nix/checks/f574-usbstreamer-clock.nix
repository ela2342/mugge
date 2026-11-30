# f574-usbstreamer-clock.nix — F-574: the USBStreamer clock selector is
# pinned to Internal before PipeWire starts.
#
# Two parts, both runnable on any CI host:
#  1. structure (eval): on every Pi 5 audio configuration the user PipeWire
#     unit's ExecStartPre runs exactly the module's pin script; on the Pi 4
#     configurations it does not (not verified there).
#  2. behaviour: the SAME script text (nix/pkgs/usbstreamer-clock-pin.nix),
#     built with a stub amixer (the control listing as worker-5's Pi 5 read
#     shows it) and a fake /proc/asound, through every case.
#
# Usage: nix build -L .#checks.<system>.f574-usbstreamer-clock
{ pkgs, nixosConfigurations }:

let
  inherit (pkgs) lib;

  pi5 = [ "mugge-pi5-deploy" ];
  pi4 = [ "mugge" "mugge-deploy" ];

  pre = c: lib.toList (c.systemd.user.services.pipewire.serviceConfig.ExecStartPre or [ ]);
  pin = c: "${c.mugge.audio.usbstreamerClock.script}";
  runsPin = name: let c = nixosConfigurations.${name}.config; in
    c.mugge.audio.usbstreamerClock.enable
    && builtins.length (builtins.filter (p: toString p == pin c) (pre c)) == 1;
  noPin = name: let c = nixosConfigurations.${name}.config; in
    !c.mugge.audio.usbstreamerClock.enable
    && !builtins.any (p: lib.hasInfix "usbstreamer-clock-pin" (toString p)) (pre c);

  structure =
    map (n: if runsPin n then "PASS ${n}: PipeWire ExecStartPre runs the F-574 clock pin once"
            else throw "f574: ${n}: PipeWire ExecStartPre does not run the clock pin exactly once") pi5
    ++ map (n: if noPin n then "PASS ${n}: no F-574 clock pin (Pi 4, not verified there)"
               else throw "f574: ${n}: clock pin present on a Pi 4 configuration") pi4;

  # The stub: the control listing from the Pi 5 (worker-5 wsa-1b 01-read),
  # its value in $STATE/value; cset writes it unless $STATE/stuck exists.
  # Every call is logged to $STATE/calls.
  stub = pkgs.writeShellScript "amixer-stub" ''
    echo "$*" >> "$STATE/calls"
    [ -e "$STATE/nocontrol" ] && { echo "amixer: Cannot find the given element" >&2; exit 1; }
    case "$3" in
      cget) ;;
      cset) [ -e "$STATE/stuck" ] || echo "$5" > "$STATE/value"; exit 0 ;;
      *) exit 2 ;;
    esac
    echo "numid=10,iface=MIXER,name='USBStreamer Clock Selector Clock Source'"
    echo "  ; type=ENUMERATED,access=rw------,values=1,items=2"
    [ -e "$STATE/noitem" ] || echo "  ; Item #0 'USBStreamer Internal Clock'"
    echo "  ; Item #1 'USBStreamer ADAT Clock'"
    echo "  : values=$(cat "$STATE/value")"
  '';
  script = pkgs.callPackage ../pkgs/usbstreamer-clock-pin.nix {
    amixer = stub; asound = "$ASOUND";
  };
in
pkgs.runCommand "f574-usbstreamer-clock" { } ''
  set -u
  log=$out
  printf '%s\n' ${lib.escapeShellArgs structure} > $log

  # case <name> <card id or -> <start value> <flags...> ; then expect rc and calls
  run() {
    name=$1; id=$2; val=$3; shift 3
    export STATE=$PWD/st-$name ASOUND=$PWD/as-$name
    mkdir -p "$STATE" "$ASOUND/card0" "$ASOUND/card1"
    echo vc4hdmi0 > "$ASOUND/card0/id"
    [ "$id" = - ] || echo "$id" > "$ASOUND/card1/id"
    echo "$val" > "$STATE/value"
    : > "$STATE/calls"
    for f in "$@"; do touch "$STATE/$f"; done
    set +e; ${script} > "$STATE/out" 2>&1; rc=$?; set -e
  }
  expect() {  # name rc final-value cset-count
    sets=$(grep -c ' cset ' "$STATE/calls" || true)
    fin=$(cat "$STATE/value")
    if [ "$rc" = "$2" ] && [ "$fin" = "$3" ] && [ "$sets" = "$4" ]; then
      echo "PASS behaviour $1: rc=$rc value=$fin csets=$sets" >> $log
    else
      echo "FAIL behaviour $1: rc=$rc (want $2) value=$fin (want $3) csets=$sets (want $4)" >&2
      cat "$STATE/out" "$STATE/calls" >&2; exit 1
    fi
  }
  set -e
  run already USBStreamer 0;           expect already-internal 0 0 0
  run adat USBStreamer 1;              expect adat-set-to-internal 0 0 1
  run stuck USBStreamer 1 stuck;       expect read-back-fails-closed 1 1 1
  run nocard - 1;                      expect no-card-is-a-no-op 0 1 0
  run noctl USBStreamer 1 nocontrol;   expect missing-control-fails-closed 1 1 0
  run noitem USBStreamer 1 noitem;     expect missing-item-fails-closed 1 1 0
  grep -q "set to Internal, read back OK" st-adat/out
  grep -q "cget name=USBStreamer Clock Selector Clock Source" st-adat/calls
  grep -q "cset name=USBStreamer Clock Selector Clock Source 0" st-adat/calls
  echo "PASS behaviour: the write names the control and item 0 (Internal)" >> $log
  cat $log
''
