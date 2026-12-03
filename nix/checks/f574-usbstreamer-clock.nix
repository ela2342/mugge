# f574-usbstreamer-clock.nix — F-574: the USBStreamer clock selector is
# pinned to Internal on the first add of the card in a boot, read back only
# on later adds (ruling: team-lead from Arch + AE).
#
# Two parts, both runnable on any CI host:
#  1. structure (eval): on every Pi 5 audio configuration the udev add rule
#     starts usbstreamer-clock.service, which runs exactly the module's
#     script, keeps its marker until the next boot, and is not tied to
#     PipeWire (no ExecStartPre, no Before/Requires); on the Pi 4
#     configurations there is no unit and no rule.
#  2. behaviour: the SAME script text (nix/pkgs/usbstreamer-clock-pin.nix),
#     built with a stub amixer (the control listing as worker-5's Pi 5 read
#     shows it), a fake /proc/asound and a temp marker dir, through every
#     case.
#
# Usage: nix build -L .#checks.<system>.f574-usbstreamer-clock
{ pkgs, nixosConfigurations }:

let
  inherit (pkgs) lib;

  pi5 = [ "mugge-pi5-deploy" ];
  pi4 = [ "mugge" "mugge-deploy" ];

  rule = ''SUBSYSTEM=="sound", KERNEL=="card*", ATTR{id}=="USBStreamer", ACTION=="add", TAG+="systemd", ENV{SYSTEMD_WANTS}+="usbstreamer-clock.service"'';
  pwPre = c: map toString (lib.toList (c.systemd.user.services.pipewire.serviceConfig.ExecStartPre or [ ]));
  pi5Ok = name: let c = nixosConfigurations.${name}.config;
      u = c.systemd.services.usbstreamer-clock or null;
      sc = if u == null then { } else u.serviceConfig; in
    c.mugge.audio.usbstreamerClock.enable
    && u != null
    && sc.Type == "oneshot"
    && toString sc.ExecStart == "${c.mugge.audio.usbstreamerClock.script}"
    && sc.RuntimeDirectory == "mugge-usbstreamer-clock"
    && sc.RuntimeDirectoryPreserve == "yes"
    && lib.hasInfix rule c.services.udev.extraRules
    # It does not block PipeWire (ruling 4): no ordering or dependency.
    && u.wantedBy == [ ] && u.requiredBy or [ ] == [ ]
    && !(lib.any (lib.hasInfix "pipewire") (u.before ++ u.requiredBy or [ ]))
    && !(lib.any (lib.hasInfix "usbstreamer-clock-pin") (pwPre c));
  pi4Ok = name: let c = nixosConfigurations.${name}.config; in
    !c.mugge.audio.usbstreamerClock.enable
    && !(c.systemd.services ? usbstreamer-clock)
    && !(lib.hasInfix "usbstreamer-clock.service" c.services.udev.extraRules);

  structure =
    map (n: if pi5Ok n then "PASS ${n}: udev add rule -> usbstreamer-clock.service (the pin script, marker kept per boot, not tied to PipeWire)"
            else throw "f574: ${n}: the F-574 udev rule / unit is not as ruled") pi5
    ++ map (n: if pi4Ok n then "PASS ${n}: no F-574 unit or rule (Pi 4, not verified there)"
               else throw "f574: ${n}: F-574 unit or rule present on a Pi 4 configuration") pi4;

  # The stub: the control listing from the Pi 5 (worker-5 wsa-1b-recover
  # 03-safe.txt l.222-226), its value in $STATE/value; cset writes it unless
  # $STATE/stuck exists. Like amixer, it finds the control only by its EXACT
  # name (nearctl: the device's control is named differently). Every call is
  # logged to $STATE/calls.
  stub = pkgs.writeShellScript "amixer-stub" ''
    echo "$*" >> "$STATE/calls"
    real="name=USBStreamer Clock Selector Clock Source"
    [ -e "$STATE/nearctl" ] && real="name=USBStreamer Clock Selector Clock Source 1"
    if [ -e "$STATE/nocontrol" ] || [ "$4" != "$real" ]; then
      echo "amixer: Cannot find the given element" >&2; exit 1
    fi
    case "$3" in
      cget) ;;
      cset) [ -e "$STATE/stuck" ] || echo "$5" > "$STATE/value"; exit 0 ;;
      *) exit 2 ;;
    esac
    echo "numid=10,iface=MIXER,name='USBStreamer Clock Selector Clock Source'"
    echo "  ; type=ENUMERATED,access=rw------,values=1,items=2"
    if [ -e "$STATE/nearitem" ]; then echo "  ; Item #0 'USBStreamer Internal Clock (48k)'"
    elif [ -e "$STATE/shortitem" ]; then echo "  ; Item #0 'Internal'"
    elif [ ! -e "$STATE/noitem" ]; then echo "  ; Item #0 'USBStreamer Internal Clock'"; fi
    echo "  ; Item #1 'USBStreamer ADAT Clock'"
    echo "  : values=$(cat "$STATE/value")"
  '';
  script = pkgs.callPackage ../pkgs/usbstreamer-clock-pin.nix {
    amixer = stub; asound = "$ASOUND"; marker = "$MARKER";
  };
in
pkgs.runCommand "f574-usbstreamer-clock" { } ''
  set -u
  log=$out
  printf '%s\n' ${lib.escapeShellArgs structure} > $log

  # setup <name> <card id or -> <start value> [flags: stuck nocontrol noitem
  # later pcmopen]; then go runs the script once (more runs share the state).
  setup() {
    name=$1; id=$2; val=$3; shift 3
    export STATE=$PWD/st-$name ASOUND=$PWD/as-$name MARKER=$PWD/mk-$name
    mkdir -p "$STATE" "$ASOUND/card0" "$ASOUND/card1/pcm0p/sub0"
    echo vc4hdmi0 > "$ASOUND/card0/id"
    [ "$id" = - ] || echo "$id" > "$ASOUND/card1/id"
    echo closed > "$ASOUND/card1/pcm0p/sub0/status"
    echo "$val" > "$STATE/value"
    : > "$STATE/calls"
    for f in "$@"; do
      case "$f" in
        later) mkdir -p "$MARKER"; : > "$MARKER/first-add-done" ;;
        pcmopen) printf 'state: RUNNING\n' > "$ASOUND/card1/pcm0p/sub0/status" ;;
        *) touch "$STATE/$f" ;;
      esac
    done
  }
  go() { set +e; ${script} > "$STATE/out" 2>&1; rc=$?; set -e; }
  expect() {  # label rc final-value cset-count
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
  setup a USBStreamer 1;               go; expect first-add-adat-write-and-verify 0 0 1
  test -e mk-a/first-add-done
  grep -q "cset name=USBStreamer Clock Selector Clock Source 0" st-a/calls
  grep -q "set to Internal, read back OK" st-a/out
  echo "PASS behaviour: the first add writes item 0 (Internal) by name and marks the boot" >> $log
  # The same boot: a replug finds ADAT -> read-back only, the unit fails.
  echo 1 > st-a/value;                 go; expect same-boot-replug-adat-read-only-fails 1 1 1
  grep -q "later add (replug)" st-a/out
  setup b USBStreamer 0;               go; expect first-add-already-internal-no-write 0 0 0
  setup c USBStreamer 1 later;         go; expect later-add-adat-read-only-fails 1 1 0
  setup d USBStreamer 0 later;         go; expect later-add-internal-ok 0 0 0
  setup e USBStreamer 1 pcmopen;       go; expect first-add-pcm-open-no-write-fails 1 1 0
  setup f USBStreamer 1 stuck;         go; expect first-add-read-back-fails 1 1 1
  setup g - 1;                         go; expect no-card-is-a-no-op 0 1 0
  setup h USBStreamer 1 nocontrol;     go; expect missing-control-fails 1 1 0
  setup i USBStreamer 1 noitem;        go; expect missing-item-fails 1 1 0
  # Exact names only (team-lead): a near-miss control or item is not taken.
  setup j USBStreamer 1 nearctl;       go; expect near-miss-control-name-fails 1 1 0
  setup k USBStreamer 1 nearitem;      go; expect near-miss-item-name-fails 1 1 0
  setup l USBStreamer 1 shortitem;     go; expect item-named-just-Internal-fails 1 1 0
  grep -q "no item 'USBStreamer Internal Clock'" st-k/out
  cat $log
''
