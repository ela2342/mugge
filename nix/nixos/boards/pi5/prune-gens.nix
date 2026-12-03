# prune-gens.nix — steps 1-3 of the Pi 5 bootloader hook (bootloader.nix)
#
# Usage: install-pi5-gen <fw> <template> <profiles> <booted> <chosen> [--stage-only] <toplevel>
#   <fw>        FAT root (/boot/firmware); must be absolute and a mounted vfat
#   <template>  config.txt with @ID@ for <id8> (bootloader.nix configTxt)
#   <profiles>  system profile directory (/nix/var/nix/profiles)
#   <booted>    /run/booted-system (absent in the nixos-install chroot)
#   <chosen>    /proc/device-tree/chosen/os_prefix, the prefix the firmware
#               booted from
#   <toplevel>  the system toplevel being activated
# The hook passes its own arguments last, unchanged, so nixos-rebuild's
# call `install-pi5-bootloader <toplevel>` arrives here as the final
# argument.
#
# --stage-only (architect 993d02b6 Q1, SecSpec 6e3cfa20 SO1/SO2): runs
# every check and step 1 exactly as below, renders and checks
# config.txt.new, prints it to stdout and removes it, then exits 0 before
# the rename. If the print fails, config.txt.new is removed and the run
# dies (SecSpec 9a5105ce SO3). config.txt, gens/ and g/MAP.txt are not
# written and nothing
# is pruned. Selected only by this argument, never by the environment; a
# line with "STAGE-ONLY" goes to stderr. Any other option, or arguments in
# another order, is refused before anything is written.
#
# <id> is the 32-character toplevel hash, <id8> its first idLen
# characters (US-172 layout L1s, architect ruling 04d8b687). A directory
# g/<id8> is "present" for <id> only if its .complete holds <id>.
#
# 1. Generation: build g/<id8> (via g/<id8>.tmp), or reuse it if its
#    .complete holds <id>. Another <id> there is an <id8> collision: die.
# 2. Pointer: every file the firmware opens must exist in g/<id8>/ and fit
#    its path class limit (architect 2b485056 item 4.6), and the new
#    config.txt must end with the os_prefix= line and exactly one newline
#    (architect 03f33254); then write config.txt. A die before this point
#    leaves config.txt unchanged and removes a generation built by this
#    run; a reused one is never removed (architect 1bed8ff7 F1).
# 3. Prune, only if the previous os_prefix= is known (architect 63e41531
#    A3; otherwise nothing is deleted). Keeps new, previous, booted,
#    chosen and the newest other present generation, so >=2 generations
#    remain whenever >=2 exist (AC2a). "Newest other present" is the
#    highest-numbered system-N-link whose id is not <new> and that is
#    present in g/. Directories are only ever kept, never recreated.
#    F-594 (Architect): the PINNED rollback generations (bootloader.nix
#    pi5Pinned, <id8> names) are kept too, so a rollback survives on
#    purpose, not by being the newest other present one.
#    Then rewrites g/MAP.txt (profile generation -> id ->
#    present/legacy/pruned).
#
# Legacy layout gens/<id> (SecSpec acb8fb17 L1-L3, architect 63e41531
# M4-M6): removed only if previous, booted and chosen are all known and
# two post-fix generations are present in g/ (so never on the first L1s
# deploy). Kept: previous, booted, chosen. Only names of exactly 32 Nix
# base32 characters (or that plus .tmp) are removed; gens/MAP.txt goes
# after g/MAP.txt is written, and gens/ itself only by rmdir. Nothing
# else at the FAT root is touched.
#
# A separate script so that nix/checks/pi5-prune-gens.nix runs exactly
# this code against fake directories. It holds no store path except its
# PATH line; binPath is exported so the check can swap in host tools (and
# a findmnt stub) and nothing else.
{ lib, pkgs, idLen, container, KERNEL_CLASS_MAX, OVERLAY_CLASS_MAX, dtbs, configTemplate
, pinned ? [ ] }:

let
  binPath = lib.makeBinPath [ pkgs.coreutils pkgs.gnused pkgs.util-linux ];
  # Case pattern for n characters of the Nix base32 alphabet (no e o t u).
  b32 = n: lib.concatStrings (lib.genList (_: "[0-9a-df-np-sv-z]") n);
  # F-594: every pinned name is an <id8> (idLen Nix base32 characters).
  pinnedOk = builtins.all (p: builtins.match "[0-9a-df-np-sv-z]{${toString idLen}}" p != null) pinned;
  pinnedLine = "pinned=${lib.escapeShellArg (lib.concatStringsSep " " pinned)}";
  containerDir = lib.removeSuffix "/" container;
  templateFile = pkgs.writeText "pi5-config.txt" configTemplate;
in
assert lib.assertMsg pinnedOk "prune-gens: pinned generations must be <id8> names: ${toString pinned}";
pkgs.writeShellScript "install-pi5-gen" ''
  set -euo pipefail
  export PATH=${binPath}
  export LC_ALL=C
  # F-594: the pinned rollback generations (<id8>), never pruned.
  ${pinnedLine}

  die() { echo "install-pi5-gen: $*" >&2; exit 1; }
  ispinned() { for p in $pinned; do [ "$p" != "$1" ] || return 0; done; return 1; }

  usage="usage: install-pi5-gen <fw> <template> <profiles> <booted> <chosen> [--stage-only] <toplevel>"
  [ "$#" -ge 6 ] || die "$usage"
  fw="$1"
  template="$2"
  profiles="$3"
  bootedlink="$4"
  chosenfile="$5"
  shift 5
  stageonly=""
  case "$#:$1" in
    "2:--stage-only") stageonly=1; shift ;;
    1:-*|2:-*) die "unknown option '$1'; $usage" ;;
    1:*) ;;
    *) die "$usage" ;;
  esac
  top="$1"
  [ -z "$stageonly" ] || echo "install-pi5-gen: STAGE-ONLY: writes only the generation directory; config.txt is not written and nothing is pruned" >&2

  # Never work on an empty or relative root, and never write the
  # generation tree into the root filesystem by mistake (SecSpec L5).
  # Inside the nixos-install chroot the target's /mnt/boot/firmware
  # appears as /boot/firmware, so the same check covers the install.
  [ -n "$fw" ] || die "empty FAT root"
  case "$fw" in /*) ;; *) die "FAT root '$fw' is not absolute" ;; esac
  fstype=$(findmnt -n -o FSTYPE --mountpoint "$fw" || true)
  [ "$fstype" = vfat ] || die "$fw is not a mounted vfat filesystem (got '$fstype')"

  # Firmware path class limits (US-172 R1, inclusive; bootloader.nix).
  KERNEL_CLASS_MAX=${toString KERNEL_CLASS_MAX}
  OVERLAY_CLASS_MAX=${toString OVERLAY_CLASS_MAX}

  g="$fw/${containerDir}"
  legacy="$fw/gens"
  short() { echo "$1" | cut -c1-${toString idLen}; }
  # present <id>: g/<id8> is a complete generation of exactly <id>.
  present() { [ -n "$1" ] && [ "$(cat "$g/$(short "$1")/.complete" 2>/dev/null)" = "$1" ]; }

  toplevel=$(readlink -f "$top")
  id=$(basename "$toplevel" | cut -c1-32)
  case "$id" in
    ${b32 32}) ;;
    *) die "unexpected toplevel id '$id'" ;;
  esac
  id8=$(short "$id")
  prefix="${container}$id8/"
  gen="$g/$id8"

  # The names config.txt asks for come from the template, so the copies
  # and the pointer cannot drift apart.
  tval() {
    [ "$(sed -n "/$1/p" "$template" | wc -l)" -eq 1 ] || die "config template: need exactly one $2 line"
    v=$(sed -n "s/$1/\1/p" "$template")
    case "$v" in ""|.*|*[!0-9A-Za-z._-]*) die "config template: bad $2 value '$v'" ;; esac
    echo "$v"
  }
  kname=$(tval '^kernel=\(.*\)$' kernel=)
  iname=$(tval '^initramfs \([^ ]*\) followkernel$' initramfs)
  cname=$(tval '^cmdline=\(.*\)$' cmdline=)
  overlays=$(sed -n 's/^dtoverlay=\([^,]*\).*$/\1/p' "$template")
  # Checked before any word splitting of $overlays.
  [ -z "$(printf '%s\n' "$overlays" | sed '/^$/d; /^[0-9A-Za-z_-][0-9A-Za-z._-]*$/d')" ] \
    || die "config template: bad dtoverlay name"
  [ "$(sed -n '/^os_prefix=/p' "$template")" = "os_prefix=${container}@ID@/" ] \
    || die "config template: need exactly one os_prefix=${container}@ID@/ line"

  # Previous pointer: the single os_prefix= line of the old config.txt,
  # wherever it is (architect 63e41531 A1). Zero or several such lines,
  # or any value but the two forms below: unknown.
  prev=""
  if [ -f "$fw/config.txt" ] && [ "$(sed -n '/^os_prefix=/p' "$fw/config.txt" | wc -l)" -eq 1 ]; then
    prev=$(sed -n 's/^os_prefix=//p' "$fw/config.txt")
  fi
  prevknown=""
  prev8=""
  prevlegacy=""
  case "$prev" in
    ${container}${b32 idLen}/) prevknown=1; prev8=''${prev#${container}}; prev8=''${prev8%/} ;;
    gens/${b32 32}/) prevknown=1; prevlegacy=''${prev#gens/}; prevlegacy=''${prevlegacy%/} ;;
  esac

  # Booted and chosen: "" when unknown (SecSpec L2: an unknown value never
  # widens a delete).
  booted=""
  if [ -e "$bootedlink" ]; then
    b=$(readlink -f "$bootedlink" || true)
    b=$(basename "$b" | cut -c1-32)
    case "$b" in ${b32 32}) booted="$b" ;; esac
  fi
  booted8=""
  [ -z "$booted" ] || booted8=$(short "$booted")
  chosenknown=""
  chosen8=""
  chosenlegacy=""
  if [ -r "$chosenfile" ] && c=$(tr -d '\0' < "$chosenfile"); then
    case "$c" in
      ${container}${b32 idLen}/) chosenknown=1; chosen8=''${c#${container}}; chosen8=''${chosen8%/} ;;
      gens/${b32 32}/) chosenknown=1; chosenlegacy=''${c#gens/}; chosenlegacy=''${chosenlegacy%/} ;;
    esac
  fi

  mkdir -p "$g"
  # A generation this run built is removed again if the run dies before
  # it is staged or pointed at, so a refusal leaves no valid .complete
  # that could count as a post-fix generation (architect 1bed8ff7 F1).
  built=""
  trap '[ -z "$built" ] || rm -rf "$gen" "$gen.tmp" || true; rm -f "$fw/config.txt.new" || true' EXIT

  # 1. Generation directory. An existing one is reused only if its
  # .complete names this <id>; another <id> is an <id8> collision
  # (architect a8f9d760 S4).
  if [ -e "$gen/.complete" ]; then
    have=$(cat "$gen/.complete")
    [ "$have" = "$id" ] || die "id8 $id8 already holds toplevel $have, new toplevel $id." \
      "config.txt is unchanged and the running system is unaffected." \
      "Fix: any configuration change re-hashes the toplevel, or remove $gen/ once it is neither booted nor prev."
  else
    kdir=$(dirname "$(readlink -f "$toplevel/kernel")")
    rm -rf "$gen.tmp" "$gen"
    mkdir -p "$gen.tmp"
    cp -L --no-preserve=mode "$toplevel/kernel" "$gen.tmp/$kname"
    cp -L --no-preserve=mode "$toplevel/initrd" "$gen.tmp/$iname"
    echo "init=$toplevel/init $(cat "$toplevel/kernel-params")" > "$gen.tmp/$cname"
    for dtb in ${lib.escapeShellArgs dtbs}; do
      cp -L --no-preserve=mode "$kdir/dtbs/broadcom/$dtb" "$gen.tmp/$dtb"
    done
    cp -rL --no-preserve=mode "$kdir/dtbs/overlays" "$gen.tmp/overlays"
    # The firmware only uses a prefixed overlays/ if it has a README.
    echo "Overlays for NixOS generation $toplevel" > "$gen.tmp/overlays/README"
    sync -f "$gen.tmp"
    mv "$gen.tmp" "$gen"
    built=1
    echo "$id" > "$gen/.complete.new"
    sync "$gen/.complete.new"
    mv "$gen/.complete.new" "$gen/.complete"
    sync "$gen/.complete" "$g"
  fi

  # 2. Pointer. Never point at an incomplete generation, nor at one the
  # firmware cannot read in full: every file it opens must exist and fit
  # its class limit (2b485056 item 4.6).
  [ "$(cat "$gen/.complete" 2>/dev/null)" = "$id" ] || die "$gen is incomplete; config.txt is unchanged"
  fits() {
    p="$prefix$3"
    [ -f "$gen/$3" ] || die "$p is missing; config.txt is unchanged"
    [ "''${#p}" -le "$2" ] || die "$p is ''${#p} characters, over the $1 class limit $2; config.txt is unchanged"
  }
  for f in "$kname" "$iname" "$cname" ${lib.escapeShellArgs dtbs}; do
    fits kernel "$KERNEL_CLASS_MAX" "$f"
  done
  for f in README overlay_map.dtb hat_map.dtb; do
    fits overlay "$OVERLAY_CLASS_MAX" "overlays/$f"
  done
  for o in $overlays; do
    fits overlay "$OVERLAY_CLASS_MAX" "overlays/$o.dtbo"
  done
  new="$fw/config.txt.new"
  sed "s|@ID@|$id8|" "$template" > "$new"
  # The bytes written end with the os_prefix= line and exactly one
  # newline: an unterminated last line may be lost (architect 03f33254).
  # The last byte is a newline, and the last line (so not a blank one) is
  # os_prefix=.
  if ! { [ -z "$(tail -c1 "$new")" ] && [ "$(tail -n1 "$new")" = "os_prefix=$prefix" ]; }; then
    rm -f "$new"
    die "config.txt.new does not end with os_prefix=$prefix and exactly one newline; config.txt is unchanged"
  fi
  # Stage-only ends here, the one point where it differs (993d02b6 Q1).
  if [ -n "$stageonly" ]; then
    if ! cat "$new"; then
      rm -f "$new"
      die "could not print config.txt.new; config.txt is unchanged"
    fi
    built=""
    rm -f "$new"
    echo "install-pi5-gen: STAGE-ONLY: $gen staged; config.txt unchanged, nothing pruned" >&2
    exit 0
  fi
  sync "$new"
  built=""
  mv -f "$new" "$fw/config.txt"
  sync "$fw"

  # 3. Prune. Unknown previous pointer: delete nothing (63e41531 A3).
  echo "install-pi5-gen: config.txt points at $prefix; prune step" >&2
  # Newest other present generation. Compare N numerically (10 > 9), not
  # in glob order.
  alt8=""
  altn=-1
  for link in "$profiles"/system-*-link; do
    [ -e "$link" ] || continue
    n=$(basename "$link" | sed 's/^system-\(.*\)-link$/\1/')
    case "$n" in ""|*[!0-9]*) continue ;; esac
    h=$(basename "$(readlink -f "$link")" | cut -c1-32)
    [ "$h" != "$id" ] || continue
    present "$h" || continue
    if [ "$n" -gt "$altn" ]; then
      alt8=$(short "$h")
      altn="$n"
    fi
  done

  if [ -n "$prevknown" ]; then
    for d in "$g"/*/; do
      d=''${d%/}
      [ -d "$d" ] && [ ! -L "$d" ] || continue
      name=$(basename "$d")
      case "$name" in
        "$id8"|"$prev8"|"$booted8"|"$chosen8"|"$alt8") ;;
        ${b32 idLen}|${b32 idLen}.tmp)
          if ispinned "$name"; then
            echo "install-pi5-gen: keeping pinned rollback $name (F-594)" >&2
          else
            rm -rf "$d"
          fi ;;
      esac
    done
  fi

  # Post-fix generations present in g/ after the prune.
  npost=0
  for d in "$g"/*/; do
    d=''${d%/}
    [ -d "$d" ] && [ ! -L "$d" ] || continue
    name=$(basename "$d")
    case "$name" in ${b32 idLen}) ;; *) continue ;; esac
    c=$(cat "$d/.complete" 2>/dev/null || true)
    case "$c" in ${b32 32}) ;; *) continue ;; esac
    [ "$(short "$c")" = "$name" ] || continue
    npost=$((npost + 1))
  done

  legacygo=""
  if [ -n "$prevknown" ] && [ -n "$booted" ] && [ -n "$chosenknown" ] && [ "$npost" -ge 2 ] \
    && present "$id" && [ -d "$legacy" ] && [ ! -L "$legacy" ]; then
    legacygo=1
  fi
  if [ -n "$legacygo" ]; then
    for d in "$legacy"/*/; do
      d=''${d%/}
      [ -d "$d" ] && [ ! -L "$d" ] || continue
      name=$(basename "$d")
      case "$name" in
        "$prevlegacy"|"$booted"|"$chosenlegacy") ;;
        ${b32 32}|${b32 32}.tmp) rm -rf "$d" ;;
      esac
    done
    sync "$fw"
  fi

  # Map of profile generations to directories, for manual recovery.
  : > "$g/MAP.txt.new"
  for link in "$profiles"/system-*-link; do
    [ -e "$link" ] || continue
    n=$(basename "$link" | sed 's/^system-\(.*\)-link$/\1/')
    case "$n" in ""|*[!0-9]*) continue ;; esac
    h=$(basename "$(readlink -f "$link")" | cut -c1-32)
    state=pruned
    if present "$h"; then
      state=present
    elif [ -e "$legacy/$h/.complete" ]; then
      state=legacy
    fi
    echo "$n $h $state" >> "$g/MAP.txt.new"
  done
  sort -n "$g/MAP.txt.new" -o "$g/MAP.txt.new"
  sync "$g/MAP.txt.new"
  mv -f "$g/MAP.txt.new" "$g/MAP.txt"
  sync "$g"

  # gens/MAP.txt only after g/MAP.txt is on disk (SecSpec 8d1e41d2).
  if [ -n "$legacygo" ]; then
    rm -f "$legacy/MAP.txt" "$legacy/MAP.txt.new"
    rmdir "$legacy" 2>/dev/null || true
    sync "$fw"
  fi
'' // { inherit binPath templateFile configTemplate idLen container KERNEL_CLASS_MAX OVERLAY_CLASS_MAX dtbs pinned pinnedLine; }
