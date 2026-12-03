# board-guard.nix — structural assertions over all NixOS configurations (US-163)
#
# Eval-only regression guard: evaluates every Pi 4 and Pi 5 configuration
# and asserts the board facts that must not drift (QE option (a)). Nothing
# is built for aarch64; the check derivation itself is a text file listing
# the passed assertions, so it runs on any CI host.
#
# Usage: nix build .#checks.<system>.board-guard
# cachedKernel: nixpkgs' aarch64-linux linux_rpi4, the kernel that
# cache.nixos.org substitutes (no local build for the bootstrap).
{ pkgs, nixosConfigurations, cachedKernel }:

let
  inherit (pkgs) lib;

  cfg = name: nixosConfigurations.${name}.config;

  # Every assertion is { name, ok }. A failure aborts evaluation with the
  # configuration and assertion name.
  check = conf: name: ok:
    if ok then "PASS ${conf}: ${name}"
    else throw "board-guard: ${conf}: ${name} FAILED";

  # The hook is exactly one exec of the store path the pi5-prune-gens
  # check runs, with the rendered config template, the fixed paths and its
  # own arguments last and unchanged ("$@"). So it reads no environment
  # and adds no mode of its own: install-pi5-gen alone parses
  # [--stage-only] <toplevel> (SecSpec 6e3cfa20 SO1), and the check runs
  # it in that form. Context is dropped only for the string comparison;
  # the first line is writeShellScript's #! line.
  hookText = c: builtins.unsafeDiscardStringContext c.boot.loader.external.installHook.text;
  hookForm = c: text: let s = c.system.build.pi5PruneGens; in
    builtins.filter (l: l != "") (lib.tail (lines text)) == map builtins.unsafeDiscardStringContext [
      "set -euo pipefail"
      "exec ${s} /boot/firmware ${s.templateFile} \\"
      "  /nix/var/nix/profiles /run/booted-system /proc/device-tree/chosen/os_prefix \"$@\""
    ];
  hookRunsPrune = c: hookForm c (hookText c)
    && c.system.build.pi5PruneGens.configTemplate == configTxt c;
  hasNoauto = c: builtins.elem "noauto" c.fileSystems."/boot/firmware".options;
  hasUs156Route = c: c.networking.interfaces ? end0
    && c.networking.interfaces.end0.ipv4.routes != [ ];
  fw = c: c.networking.firewall;
  tcpPorts = c: (fw c).allowedTCPPorts;
  # Every way a TCP port can be opened: global and per-interface lists and
  # ranges.
  ifaceFw = c: builtins.attrValues (fw c).interfaces;
  allTcpPorts = c: tcpPorts c ++ lib.concatMap (i: i.allowedTCPPorts) (ifaceFw c);
  allTcpRanges = c: (fw c).allowedTCPPortRanges ++ lib.concatMap (i: i.allowedTCPPortRanges) (ifaceFw c);
  allUdp = c: (fw c).allowedUDPPorts ++ (fw c).allowedUDPPortRanges
    ++ lib.concatMap (i: i.allowedUDPPorts ++ i.allowedUDPPortRanges) (ifaceFw c);
  tcpOpen = c: port: builtins.elem port (allTcpPorts c)
    || builtins.any (r: r.from <= port && port <= r.to) (allTcpRanges c);
  firewalled = c: (fw c).enable && c.networking.nftables.enable;
  withPassword = c: lib.filterAttrs (_: u:
    u.password != null || u.initialPassword != null || u.initialHashedPassword != null
    || u.hashedPasswordFile != null
    || (u.hashedPassword != null && u.hashedPassword != "!")) c.users.users;
  hifiberryModules = [ "snd_soc_hifiberry_dacplus" "snd_soc_pcm512x_i2c" "snd_soc_pcm512x" "clk_hifiberry_dacpro" ];
  ssh = c: c.services.openssh.settings;
  rootKeys = c: c.users.users.root.openssh.authorizedKeys.keys;
  configTxt = c: c.system.build.pi5ConfigTxt;
  # Text predicates take the rendered config.txt (with @ID@), so the
  # negative cases below can feed them altered texts.
  lines = t: lib.splitString "\n" t;
  txtLines = c: lines (configTxt c);
  hasVc4 = c: lib.hasInfix "dtoverlay=vc4-kms-v3d-pi5" (configTxt c);
  lineIdx = t: re: lib.lists.findFirstIndex (l: builtins.match re l != null) null (lines t);
  # US-172 R1 (architect rulings 04d8b687, 56271517, 94817076): the
  # firmware skips any file whose path is too long. Every path it opens,
  # built from the rendered config.txt with @ID@ at its real length
  # (<id8>), in two classes with inclusive limits (bootloader.nix).
  txtValues = t: re: lib.concatMap (l: let m = builtins.match re l; in
    if m == null then [ ] else m) (lines t);
  txtValue = t: re: let v = txtValues t re; in
    if builtins.length v == 1 then builtins.head v else null;
  osFiles = t: [ (txtValue t "kernel=(.*)") (txtValue t "initramfs ([^ ]+) followkernel")
    (txtValue t "cmdline=(.*)") ];
  dtoverlays = t: txtValues t "dtoverlay=([^,]*).*";
  # The prefix the firmware sees: <container><id8>/.
  fwPrefix = c: t: let v = txtValue t "os_prefix=(.*)"; b = c.system.build; in
    if v == "${b.pi5Container}@ID@/"
    then lib.replaceStrings [ "@ID@" ] [ (lib.concatStrings (lib.genList (_: "x") b.pi5IdLen)) ] v
    else null;
  kernelPaths = c: t: map (f: fwPrefix c t + f) (osFiles t ++ c.system.build.pi5Dtbs);
  overlayPaths = c: t: map (f: fwPrefix c t + "overlays/" + f)
    ([ "README" "overlay_map.dtb" "hat_map.dtb" ] ++ map (o: "${o}.dtbo") (dtoverlays t));
  within = max: p: builtins.stringLength p <= max;
  wellFormed = c: t: fwPrefix c t != null && lib.all (v: v != null) (osFiles t) && dtoverlays t != [ ];
  kernelFits = c: t: wellFormed c t && lib.all (within c.system.build.pi5KernelClassMax) (kernelPaths c t);
  overlayFits = c: t: wellFormed c t && lib.all (within c.system.build.pi5OverlayClassMax) (overlayPaths c t);
  # US-172 (AE 1a3addf3 B1): HDMI audio off on the vc4 line, and
  # dtparam=audio=off, which sets the vc4 overlay's parameter, directly
  # after that line.
  vc4Line = "dtoverlay=vc4-kms-v3d-pi5,noaudio";
  vc4Noaudio = t: builtins.elem vc4Line (lines t);
  audioOff = t: builtins.elem "dtparam=audio=off" (lines t);
  audioOffAfterVc4 = t: let i = lineIdx t (lib.escapeRegex vc4Line); in
    i != null && i + 1 < builtins.length (lines t) && builtins.elemAt (lines t) (i + 1) == "dtparam=audio=off";

  # The os_prefix= line is last, followed by exactly one "\n": an
  # unterminated last line may be lost (architect 03f33254).
  endsWithPrefix = t: let ls = lines t; n = builtins.length ls; in
    n >= 2 && builtins.elemAt ls (n - 1) == ""
      && builtins.match "os_prefix=.+" (builtins.elemAt ls (n - 2)) != null;

  # Negative cases: each alters the real rendered text in one way, and
  # the predicate must reject it (QE 74504b2f, 3f80f141, d272764d). Each
  # alteration must change the text, or the case is void.
  altered = t: from: to: let r = lib.replaceStrings [ from ] [ to ] t; in
    if r == t then throw "board-guard: negative case alters nothing ('${from}')" else r;
  filler = n: lib.concatStrings (lib.genList (_: "k") n);
  prefixLen = c: builtins.stringLength c.system.build.pi5Container + c.system.build.pi5IdLen + 1;
  # A kernel= name whose path is n characters.
  kernelAt = c: n: altered (configTxt c) "\nkernel=Image\n" "\nkernel=${filler (n - prefixLen c)}\n";
  # An extra dtoverlay= whose .dtbo path is n characters.
  overlayName = c: n: filler (n - prefixLen c - builtins.stringLength "overlays/" - builtins.stringLength ".dtbo");
  overlayAt = c: n: configTxt c + "dtoverlay=${overlayName c n}\n";
  overlayPath = c: n: fwPrefix c (overlayAt c n) + "overlays/${overlayName c n}.dtbo";
  # Each case is { name, got, want }: got is the predicate's own result on
  # the altered text, and the log line names it, so every rejection shows
  # as "rejects (red)" in the CI log (QE 1ce1ea98). want = false for a
  # rejection, true for the at-the-limit cases. A sanity condition on the
  # altered text itself throws instead of passing silently.
  sane = cond: msg: v: if cond then v else throw "board-guard: negative case setup broken (${msg})";
  negatives = c: let t = configTxt c; b = c.system.build; k = b.pi5KernelClassMax; o = b.pi5OverlayClassMax; in [
    { name = "kernel path at KERNEL_CLASS_MAX (${toString k})"; want = true; got = kernelFits c (kernelAt c k); }
    { name = "kernel path at KERNEL_CLASS_MAX + 1"; want = false; got = kernelFits c (kernelAt c (k + 1)); }
    { name = "overlay path at OVERLAY_CLASS_MAX (${toString o}), in the overlay class"; want = true;
      got = builtins.elem (overlayPath c o) (overlayPaths c (overlayAt c o))
        && builtins.stringLength (overlayPath c o) == o && within o (overlayPath c o); }
    { name = "overlay path at OVERLAY_CLASS_MAX + 1"; want = false;
      got = sane (builtins.stringLength (overlayPath c (o + 1)) == o + 1) "overlay path length"
        (overlayFits c (overlayAt c (o + 1))); }
    { name = "os_prefix outside the container"; want = false;
      got = kernelFits c (altered t "os_prefix=${b.pi5Container}@ID@/" "os_prefix=@ID@/"); }
    { name = "vc4 line without noaudio"; want = false; got = vc4Noaudio (altered t vc4Line "dtoverlay=vc4-kms-v3d-pi5"); }
    { name = "no dtparam=audio=off"; want = false; got = audioOff (altered t "dtparam=audio=off\n" ""); }
    { name = "dtparam=audio=off not directly after the vc4 line"; want = false;
      got = let a = altered t "${vc4Line}\ndtparam=audio=off\n" "${vc4Line}\n" + "dtparam=audio=off\n"; in
        sane (audioOff a) "audio=off still present" (audioOffAfterVc4 a); }
    { name = "config.txt without its final newline"; want = false;
      got = sane (lib.hasSuffix "\n" t) "rendered text ends in a newline" (endsWithPrefix (lib.removeSuffix "\n" t)); }
    { name = "config.txt ending in a blank line"; want = false; got = endsWithPrefix (t + "\n"); }
    { name = "hook passing only \"$1\""; want = false;
      got = hookForm c (altered (hookText c) "os_prefix \"$@\"" "os_prefix \"$1\""); }
    { name = "hook selecting stage-only from the environment (SO1)"; want = false;
      got = hookForm c (altered (hookText c) "set -euo pipefail\n"
        "set -euo pipefail\n[ -z \"\${STAGE_ONLY-}\" ] || set -- --stage-only \"$@\"\n"); }
  ];
  verdict = v: if v then "accepts" else "rejects (red)";
  negativeChecks = c: map (n: {
    name = "negative: ${n.name}: predicate ${verdict n.got}, expected ${verdict n.want}";
    ok = n.got == n.want;
  }) (negatives c);
  greetdOnVc4 = c: lib.hasInfix
    ''DRIVERS=="vc4-drm", TAG+="systemd", ENV{SYSTEMD_WANTS}+="greetd.service"''
    c.services.udev.extraRules;
  # Audio, display and remote-desktop units the bootstrap must not have.
  audioUnitRe = ".*(pipewire|wireplumber|filter-chain|level-bridge|pcm-bridge|pi4audio|pi4-audio|wayvnc|labwc).*";
  audioUnits = c: builtins.filter (n: builtins.match audioUnitRe n != null)
    (builtins.attrNames c.systemd.services ++ builtins.attrNames c.systemd.user.services);
  # Matches the package name only; the rule content is reviewed in
  # configs/wireplumber/54-disable-other-alsa-cards.conf.
  hasCardBlock = c: builtins.any (p: lib.hasInfix "wireplumber-block-cards" p.name)
    c.services.pipewire.wireplumber.configPackages;

  # US-172 GL tools option (architect 6f394d52, QE 9e6fb25b G1-G4). The
  # same configuration with the option off, for the on/off comparisons.
  glTools = [ "glmark2" "mesa-demos" "grim" ];
  glOff = conf: (nixosConfigurations.${conf}.extendModules {
    modules = [ { mugge.pi5.glDiagnostics.enable = false; } ];
  }).config;
  pkgNames = c: map (p: p.pname or (p.name or "")) c.environment.systemPackages;
  hasAllGl = c: lib.all (n: builtins.elem n (pkgNames c)) glTools;
  hasNoGl = c: !builtins.any (n: builtins.elem n glTools) (pkgNames c);
  # G2: packages only.
  # US-183: the Mixxx autostart (dj-autostart.nix) exists on the Pi 5 full
  # system only, and labwc's autostart starts it.
  hasMixxxAutostart = c: c.systemd.user.services ? mixxx && c.systemd.user.services ? mixxx-preseed
    && lib.hasInfix "start mixxx.service" (c.environment.etc."xdg/labwc/autostart".text or "");
  noMixxxAutostart = c: !(c.systemd.user.services ? mixxx) && !(c.systemd.user.services ? mixxx-preseed)
    && !(lib.hasInfix "mixxx" (c.environment.etc."xdg/labwc/autostart".text or ""));
  unitsAndAccounts = c: map builtins.attrNames
    [ c.systemd.services c.systemd.user.services c.users.users c.users.groups ];
  # G4 (eval): the glmark2 entry builds the wayland-glesv2 flavour, which
  # is the glmark2-es2-wayland binary. The 02 read checks the file.
  glmark2Es2Wayland = c: let g = builtins.filter (p: (p.pname or "") == "glmark2") c.environment.systemPackages; in
    builtins.length g == 1
      && builtins.any (f: builtins.match "-Dflavors=(.*,)?wayland-glesv2(,.*)?" f != null) ((builtins.head g).mesonFlags or [ ]);

  # Real kernel attributes, not only our option (eval-only: no build).
  kernel = c: c.boot.kernelPackages.kernel;
  isRtKernel = c: (kernel c).modDirVersion == "6.12.62"
    && ((kernel c).structuredExtraConfig.PREEMPT_RT.tristate or null) == "y";

  # Evaluated kernel config value: unwraps lib.mkForce and reads the
  # tristate ("n" also covers `option no`). Missing means not set here.
  kconf = c: key: let v = (kernel c).structuredExtraConfig.${key} or null; in
    if v == null then null else (v.content or v).tristate or null;
  # F-366: NVMe-oF selects TLS and breaks TLS=no on every RT kernel.
  nvmeFabricsStripped = c: lib.all (k: kconf c k == "n") [ "NVME_FC" "NVME_TCP" "NVME_TARGET" ];

  # F-358: module-rt direct path, shared by all boards. The fragment is
  # checked in source (eval-only, no build) and must be the one copied into
  # the PipeWire config package. It only overrides the stock entry's args
  # (module.rt.args), so it must not load a module of its own. The match
  # is exact after whitespace normalization: no extra keys or sections.
  rtFragment = let
    lines = lib.splitString "\n" (builtins.readFile ../../configs/pipewire/05-rt-direct.conf);
    code = builtins.filter (l: builtins.match "[[:space:]]*#.*" l == null) lines;
  in lib.concatStringsSep " " (builtins.filter (t: builtins.isString t && t != "")
    (builtins.split "[[:space:]]+" (lib.concatStringsSep " " code)));
  rtDirect = c: rtFragment == lib.concatStringsSep " " [
      "module.rt.args = {" "nice.level = 20" "rt.prio = 88"
      "rt.time.soft = 200000" "rt.time.hard = 200000"
      "rtkit.enabled = false" "rtportal.enabled = false" "}" ]
    && builtins.any (p: lib.hasInfix "pipewire.conf.d/05-rt-direct.conf" (p.buildCommand or ""))
      c.services.pipewire.configPackages;

  # F-549: RT priorities (Architect root cause 35f8285f, legacy table 9bfe4c15).
  # Source confs, comments stripped and whitespace-normalised (as rtFragment).
  confCode = path: let
    lines = lib.splitString "\n" (builtins.readFile path);
    code = builtins.filter (l: builtins.match "[[:space:]]*#.*" l == null) lines;
  in lib.concatStringsSep " " (builtins.filter (t: builtins.isString t && t != "")
    (builtins.split "[[:space:]]+" (lib.concatStringsSep " " code)));
  jackConf = confCode ../../configs/pipewire/80-jack-no-autoconnect.conf;
  irqPrio = c: c.mugge.audio.usbIrqPrio;
  gmSc = c: c.systemd.user.services.pi4audio-graph-manager.serviceConfig;
  pwSc = c: c.systemd.user.services.pipewire.serviceConfig;
  noSchedPolicy = sc: !(sc ? CPUSchedulingPolicy) && !(sc ? CPUSchedulingPriority);
  # Both boards: GM is control plane, SCHED_OTHER, children reset on fork.
  rtGmChecks = c: [
    { name = "GM unit has no RT policy/priority (F-549 R3)"; ok = noSchedPolicy (gmSc c); }
    { name = "GM unit resets scheduling on fork (F-549 R1)"; ok = ((gmSc c).CPUSchedulingResetOnFork or false) == true; }
    { name = "GM unit LimitRTPRIO 0 (F-549 R3)"; ok = ((gmSc c).LimitRTPRIO or null) == 0; }
    { name = "no rt.prio key in the jack conf (clients at 83 via module-rt) (F-549)"; ok = !(lib.hasInfix "rt.prio" jackConf); }
  ];
  rtPi5Checks = c: rtGmChecks c ++ [
    { name = "FIX-1 xhci IRQ-thread unit enabled for the USBStreamer (F-549)"; ok = (irqPrio c).enable
        && (irqPrio c).cardId == "USBStreamer" && c.systemd.services ? usb-audio-irq-prio; }
    { name = "FIX-1 IRQ thread FIFO 90, above PW's data loop 88 (F-549)"; ok = (irqPrio c).priority == 90
        && lib.hasInfix "rt.prio = 88" rtFragment; }
    { name = "FIX-1 udev starts the unit on the USBStreamer card (F-549)"; ok =
        lib.hasInfix ''ATTR{id}=="USBStreamer"'' c.services.udev.extraRules
        && lib.hasInfix ''ENV{SYSTEMD_WANTS}+="usb-audio-irq-prio.service"'' c.services.udev.extraRules; }
    { name = "PipeWire unit has no whole-process FIFO override (F-020 dropped, F-549)"; ok = noSchedPolicy (pwSc c); }
    { name = "rtkit disabled (legacy table 9bfe4c15)"; ok = !c.security.rtkit.enable; }
    # Arch + SecSpec (WS-A gen 1 finding): rtkit off also drops polkit on
    # NixOS. Intended side effects: no non-root `systemctl` on system units,
    # no logind power actions (reboot/poweroff) without sudo.
    { name = "polkit disabled (follows rtkit off; WS-A gen 1)"; ok = !c.security.polkit.enable; }
  ];
  rtPi4Checks = c: rtGmChecks c ++ [
    { name = "no FIX-1 IRQ-thread unit (F-549: Pi 5 only)"; ok = !(irqPrio c).enable && !(c.systemd.services ? usb-audio-irq-prio); }
    { name = "PipeWire unit keeps F-020 fifo/88 (Pi 4 unchanged)"; ok = ((pwSc c).CPUSchedulingPolicy or null) == "fifo"
        && ((pwSc c).CPUSchedulingPriority or null) == 88; }
    { name = "rtkit kept (Pi 4 unchanged)"; ok = c.security.rtkit.enable; }
  ];
  # F-551 (D-065 rejected, D-043): WirePlumber links nothing; GM is the only
  # linker. Architect 9bfe4c15 §C, AE R1-R5.
  wpNoLinkCode = confCode ../../configs/wireplumber/56-mugge-no-wp-linking.conf;
  wpNoLinkExpected = lib.concatStringsSep " " [
    "wireplumber.profiles = {" "main = {"
    "policy.standard = disabled"
    "policy.linking.standard = disabled"
    "policy.linking.role-based = disabled"
    "policy.client.access = required"
    "policy.device.profile = required"
    "policy.device.routes = required"
    "policy.default-nodes = required"
    "policy.node = required"
    "support.standard-event-source = required"
    "hooks.stream.state = disabled"
    "}" "}" ];
  # Every other WP fragment in the repo: none may touch these features.
  wpDir = ../../configs/wireplumber;
  wpOtherFragments = builtins.filter (n: lib.hasSuffix ".conf" n && n != "56-mugge-no-wp-linking.conf")
    (builtins.attrNames (builtins.readDir wpDir));
  wpGuardedKeys = [ "policy.standard" "policy.linking" "policy.client.access" "policy.device.profile"
    "policy.device.routes" "policy.default-nodes" "policy.node" "support.standard-event-source"
    "hooks.stream.state" ];
  wpOthersClean = lib.all (n: let code = confCode (wpDir + "/${n}"); in
    !builtins.any (k: lib.hasInfix k code) wpGuardedKeys) wpOtherFragments;
  wpDeploys = c: name: builtins.any (p: lib.hasInfix "wireplumber.conf.d/${name}" (p.buildCommand or ""))
    c.services.pipewire.wireplumber.configPackages;
  pwDeploys = c: name: builtins.any (p: lib.hasInfix "pipewire.conf.d/${name}" (p.buildCommand or ""))
    c.services.pipewire.configPackages;
  # Null default sink: the top priority.session of every PW fragment we ship.
  nullSinkCode = confCode ../../configs/pipewire/22-mugge-null-default.conf;
  sessionPrios = f: map (m: lib.toInt (builtins.head m))
    (builtins.filter builtins.isList (builtins.split "priority.session = ([0-9]+)" (confCode f)));
  otherSinkPrios = lib.concatMap sessionPrios [
    ../../configs/pipewire/20-usbstreamer.conf
    ../../configs/pipewire/21-usbstreamer-playback.conf
    ../../configs/pipewire/30-filter-chain-convolver.conf ];
  nullSinkOk = lib.all (t: lib.hasInfix t nullSinkCode) [
      "factory.name = support.null-audio-sink" ''node.name = "mugge-null-default"''
      ''media.class = "Audio/Sink"'' "priority.session = 3000" "node.driver = false" ]
    && !(lib.hasInfix "priority.driver" nullSinkCode)
    && sessionPrios ../../configs/pipewire/22-mugge-null-default.conf == [ 3000 ]
    && lib.all (x: x < 3000) otherSinkPrios;
  # D-087 (owner, AE, Architect): the USBStreamer is the graph's ONLY driver
  # and never suspends on idle. On the Pi 5 it runs in IRQ mode with a fixed
  # 256-frame period x 2 (21-usbstreamer-playback-irq.conf, deployed under the
  # plain name); the Pi 4 keeps the timer-mode adapter, 1024 x 4 (Architect:
  # nothing unproven on the Pi 4). 20-usbstreamer.conf is not deployed (F-295).
  pwDir = ../../configs/pipewire;
  isPi5 = c: c.mugge.board.name == "pi5";
  usbSrcFile = c: if isPi5 c then "21-usbstreamer-playback-irq.conf" else "21-usbstreamer-playback.conf";
  pwSources = c: [ "05-rt-direct.conf" "10-audio-settings.conf" (usbSrcFile c)
    "22-mugge-null-default.conf" "30-filter-chain-convolver.conf" ];
  usbSinkName = ''node.name = "alsa_output.usb-MiniDSP_USBStreamer-00.pro-output-0"'';
  usbConf = c: confCode (pwDir + "/${usbSrcFile c}");
  countIn = needle: code: builtins.length (builtins.filter builtins.isList (builtins.split (lib.escapeRegex needle) code));
  usbSinkDefs = c: lib.foldl' (n: f: n + countIn usbSinkName (confCode (pwDir + "/${f}"))) 0 (pwSources c);
  othersNoDriver = c: lib.all (f: let code = confCode (pwDir + "/${f}"); in
      !(lib.hasInfix "priority.driver" code) && !(lib.hasInfix "node.driver = true" code))
    (lib.remove (usbSrcFile c) (pwSources c));
  convCode = confCode (pwDir + "/30-filter-chain-convolver.conf");
  pwBuild = c: lib.concatMapStrings (p: p.buildCommand or "") c.services.pipewire.configPackages;
  usbAdapterOk = c: let u = usbConf c; in
    if isPi5 c then lib.all (t: lib.hasInfix t u) [
        "factory.name = api.alsa.pcm.sink" "api.alsa.disable-tsched = true"
        "api.alsa.period-size = 256" "api.alsa.period-num = 2" ]
    else lib.all (t: lib.hasInfix t u) [ "api.alsa.period-size = 1024" "api.alsa.period-num = 4" ]
      && !(lib.hasInfix "disable-tsched" u);
  d087Checks = c: [
    { name = "exactly one USBStreamer sink definition in the deployed PW fragments (D-087)"; ok = usbSinkDefs c == 1
        && lib.all (f: pwDeploys c f) [ "05-rt-direct.conf" "10-audio-settings.conf" "21-usbstreamer-playback.conf"
          "22-mugge-null-default.conf" "30-filter-chain-convolver.conf" ]; }
    { name = "the board's USBStreamer adapter is deployed (Pi 5 IRQ file, Pi 4 timer file) (D-087)"; ok =
        if isPi5 c then lib.hasInfix "-21-usbstreamer-playback-irq.conf" (pwBuild c)
        else !(lib.hasInfix "usbstreamer-playback-irq" (pwBuild c)) && lib.hasInfix "-21-usbstreamer-playback.conf" (pwBuild c); }
    { name = if isPi5 c then "USBStreamer adapter: IRQ mode, fixed 256-frame period x2 (D-087, Pi 5)"
             else "USBStreamer adapter: timer mode 1024 x 4, unchanged (Pi 4)"; ok = usbAdapterOk c; }
    { name = "USBStreamer is the driver: node.driver true, priority.driver 2000 (D-087)"; ok =
        lib.hasInfix "node.driver = true" (usbConf c) && lib.hasInfix "priority.driver = 2000" (usbConf c); }
    { name = "USBStreamer never suspends on idle (AE, D-087)"; ok =
        lib.hasInfix "session.suspend-timeout-seconds = 0" (usbConf c) && lib.hasInfix "node.pause-on-idle = false" (usbConf c); }
    { name = "no other deployed PW fragment can drive: no priority.driver, no node.driver = true (D-087)"; ok = othersNoDriver c; }
    { name = "convolver capture + playback node.driver = false (D-087)"; ok = countIn "node.driver = false" convCode == 2; }
  ];

  # F-566 (Architect c60eae5d, b8fba3d3): shipped speaker/hardware data in the
  # store, merged with /var/lib/mugge writes into one view (both boards).
  f566Profile = "profiles/2way-200hz-markaudio-ultimax.yml";
  f566Checks = c: let e = (webUnit c).environment; sc = (webUnit c).serviceConfig;
      tmp = c.systemd.tmpfiles.rules; in [
    { name = "web UI reads speakers/hardware from the merged view (F-566)"; ok =
        (e.MUGGE_CFGROOT or "") == "%t/mugge/cfgroot"
        && (e.PI4AUDIO_SPEAKERS_DIR or "") == "%t/mugge/cfgroot/configs/speakers"
        && (e.PI4AUDIO_HARDWARE_DIR or "") == "%t/mugge/cfgroot/configs/hardware"; }
    { name = "shipped speakers/hardware are non-empty store dirs (F-566)"; ok =
        lib.hasPrefix builtins.storeDir (e.MUGGE_SPEAKERS_SHIPPED_DIR or "")
        && lib.hasPrefix builtins.storeDir (e.MUGGE_HARDWARE_SHIPPED_DIR or "")
        && builtins.readDir e.MUGGE_SPEAKERS_SHIPPED_DIR != { }
        && builtins.readDir e.MUGGE_HARDWARE_SHIPPED_DIR != { }; }
    { name = "${f566Profile} shipped as committed (F-566)"; ok =
        builtins.hashFile "sha256" "${e.MUGGE_SPEAKERS_SHIPPED_DIR}/${f566Profile}"
          == builtins.hashFile "sha256" ../../configs/speakers/${f566Profile}; }
    { name = "editor writes + calibration under /var/lib/mugge, tmpfiles ela-owned (F-566)"; ok =
        (e.MUGGE_SPEAKERS_WRITE_DIR or "") == "/var/lib/mugge/speakers"
        && (e.MUGGE_HARDWARE_WRITE_DIR or "") == "/var/lib/mugge/hardware"
        && (e.PI4AUDIO_CAL_DIR or "") == "/var/lib/mugge/calibration"
        && lib.all (d: builtins.elem "d /var/lib/mugge/${d} 0755 ela users - -" tmp) [ "speakers" "hardware" "calibration" ]; }
    { name = "the view is built before the web UI starts, in RuntimeDirectory mugge (F-566 C2-C4)"; ok =
        (sc.RuntimeDirectory or "") == "mugge"
        && builtins.any (lib.hasInfix "-m app.cfgroot") (lib.toList (sc.ExecStartPre or [ ])); }
  ];

  # F-581 (Arch 7c602b64 + 627ba451, AE fbbbd4ba): one conf reading the
  # versioned coefficient store, seeded from the AE-reviewed set by sha,
  # the loaded generation recorded at PW start, no deploy-written conf.
  f581Names = [ "combined_left_hp.wav" "combined_right_hp.wav" "combined_sub1_lp.wav" "combined_sub2_lp.wav" "dirac.wav" ];
  f581AeShas = {
    "combined_left_hp.wav" = "ef48666301157cdbd934b51039ab272df4a6a5e57eb84f19a9ae91a6a67b59f6";
    "combined_right_hp.wav" = "ef48666301157cdbd934b51039ab272df4a6a5e57eb84f19a9ae91a6a67b59f6";
    "combined_sub1_lp.wav" = "c07df63ecbf82230501fcd26cc2f8f7b589945feed13dd7f0c05c64a203880f1";
    "combined_sub2_lp.wav" = "97b9d9db69ae3abc524a3f87206b9a4c8d40a239ff30a98e4ebdcaf462e40c56";
    "dirac.wav" = "ba66409c683b6ff98cdd7464100cae1c87aba2ae29a4ade2ba093aa3bc7a65e5";
  };
  f581Reviewed = ../../configs/coeffs/markaudio-ultimax-200hz;
  noCtx = builtins.unsafeDiscardStringContext;
  convFilenames = map builtins.head (builtins.filter builtins.isList
    (builtins.split ''filename = "([^"]+)"'' convCode));
  f581Checks = c: let co = c.mugge.coeffs; e = (webUnit c).environment;
      tmp = c.systemd.tmpfiles.rules;
      pre = lib.toList (c.systemd.user.services.pipewire.serviceConfig.ExecStartPre or [ ]); in [
    { name = "convolver reads only /var/lib/mugge/coeffs/current/<5 names>, 8 filenames (F-581 D2)"; ok =
        builtins.length convFilenames == 8
        && lib.unique convFilenames == map (n: "${co.dir}/current/${n}") [
             "combined_left_hp.wav" "combined_right_hp.wav" "combined_sub1_lp.wav" "combined_sub2_lp.wav" "dirac.wav" ]
        && co.dir == "/var/lib/mugge/coeffs"; }
    { name = "seed set = the AE-reviewed set by sha256, never a dirac on ch 1-4 (F-581 D4, AE fbbbd4ba)"; ok =
        let b = co.shippedDir.buildCommand or ""; in
        lib.all (n: builtins.hashFile "sha256" (f581Reviewed + "/${n}") == f581AeShas.${n}) (lib.take 4 f581Names)
        && builtins.hashFile "sha256" ../../configs/coeffs/dirac.wav == f581AeShas."dirac.wav"
        && lib.all (n: f581AeShas.${n} != f581AeShas."dirac.wav") (lib.take 4 f581Names)
        && lib.hasInfix (noCtx "${f581Reviewed}") (noCtx b)
        && lib.hasInfix (noCtx "${../../configs/coeffs/dirac.wav}") (noCtx b); }
    { name = "PipeWire runs the coeffs seed + loaded-generation snapshot first (F-581 D4, guard)"; ok =
        let t = co.prepare.text or ""; in
        builtins.elem (lib.getExe co.prepare) pre
        && lib.hasInfix "/reviewed/$f.wav" t && lib.hasInfix "mugge-coeffs-loaded" t
        && lib.hasInfix "if [ ! -L \"$dir/current\" ]" t; }
    { name = "coeffs + rc/output are ela-owned tmpfiles dirs (F-581 D1/D2, 627ba451)"; ok =
        lib.all (r: builtins.elem r tmp) [
          "d ${co.dir} 0755 ela users - -" "d /var/lib/mugge/rc 0755 ela users - -"
          "d ${co.outputDir} 0750 ela users - -" ]; }
    { name = "web UI: store, loaded marker, shipped dir, output dir, systemctl on PATH (F-581)"; ok =
        (e.MUGGE_COEFFS_DIR or "") == co.dir
        && (e.MUGGE_COEFFS_LOADED or "") == "%t/mugge-coeffs-loaded"
        && (e.MUGGE_COEFFS_SHIPPED_DIR or "") == "${co.shippedDir}"
        && (e.PI4AUDIO_FILTER_OUTPUT_DIR or "") == co.outputDir
        && lib.hasInfix (noCtx "${c.systemd.package}/bin") (noCtx ((webUnit c).serviceConfig.Environment or "")); }
    { name = "no deploy target for a second filter-chain conf (F-581 D2)"; ok =
        !(e ? PI4AUDIO_PW_CONF_DIR) && !(e ? PI4AUDIO_SPA_CONFIG) && !(e ? PI4AUDIO_COEFFS_DIR); }
  ];

  # Limiter r4 (AE 6edb243d on r2 5ed405ab): conv_X -> gain_X -> limiter ->
  # backstop clamp_X -> out on the 4 speaker channels; th + clamps in the conf
  # = limiter-record.json (both written by limiter_ceilings.py); GM gets the
  # record; PipeWire finds the LSP plugins. No IFD: the conf text and the
  # record JSON are compared as committed.
  limRecord = builtins.fromJSON (builtins.readFile ../../configs/pipewire/limiter-record.json);
  limCtl = inst: let m = builtins.match
      ''.* name = ${inst} plugin = "([^"]+)" control = [{] ([^}]*) [}].*'' convCode; in
    if m == null then null else {
      plugin = builtins.elemAt m 0;
      ctl = builtins.listToAttrs (map (kv: { name = builtins.elemAt kv 0; value = builtins.fromJSON (builtins.elemAt kv 1); })
        (builtins.filter builtins.isList (builtins.split ''"([a-z_]+)" = (-?[0-9.e-]+)'' (builtins.elemAt m 1))));
    };
  # F-348 C5: one speaker delay node's config + controls from the conf.
  delayCtl = n: let m = builtins.match
      ''.* name = delay_${n} label = delay config = [{] "max-delay" = ([0-9.e-]+) [}] control = [{] ([^}]*) [}].*'' convCode; in
    if m == null then null else {
      maxDelay = builtins.fromJSON (builtins.elemAt m 0);
      ctl = builtins.listToAttrs (map (kv: { name = builtins.elemAt kv 0; value = builtins.fromJSON (builtins.elemAt kv 1); })
        (builtins.filter builtins.isList (builtins.split ''"([A-Za-z ()]+)" = (-?[0-9.e-]+)'' (builtins.elemAt m 1))));
    };
  clampMax = n: let m = builtins.match ''.* name = clamp_${n} label = clamp control = [{] "Min" = (-?[0-9.e-]+) "Max" = ([0-9.e-]+) [}].*'' convCode; in
    if m == null then null else { min = builtins.fromJSON (builtins.elemAt m 0); max = builtins.fromJSON (builtins.elemAt m 1); };
  limChains = { left_hp = [ "limiter_mains:in_l" "limiter_mains:out_l" ]; right_hp = [ "limiter_mains:in_r" "limiter_mains:out_r" ];
                sub1_lp = [ "limiter_sub1:in" "limiter_sub1:out" ]; sub2_lp = [ "limiter_sub2:in" "limiter_sub2:out" ]; };
  hasLink = o: i: lib.hasInfix ''{ output = "${o}" input = "${i}" }'' convCode;
  limiterChecks = c: let gm = c.systemd.user.services.pi4audio-graph-manager.serviceConfig.ExecStart;
      lv2 = c.systemd.user.services.pipewire.environment.LV2_PATH or ""; in [
    { name = "3 LSP limiters in the conf = the record: plugin, th and every pinned control (limiter r4)"; ok =
        lib.all (inst: let x = limCtl inst; r = limRecord.instances.${inst}; in
            x != null && x.plugin == r.plugin
            && lib.all (k: (x.ctl.${k} or null) == r.${k}) (lib.remove "plugin" (builtins.attrNames r))
            && builtins.attrNames x.ctl == lib.remove "plugin" (builtins.attrNames r))
          [ "limiter_mains" "limiter_sub1" "limiter_sub2" ]
        && builtins.attrNames limRecord.instances == [ "limiter_mains" "limiter_sub1" "limiter_sub2" ]; }
    { name = "pinned per r2: ovs 0, lk = at = 2 ms, rt 20 ms, mode 1 (Herm Wide), boost/alr off (limiter r4)"; ok =
        lib.all (inst: let r = limRecord.instances.${inst}; in
            r.ovs == 0 && r.lk == 2.0 && r.at == 2.0 && r.rt == 20.0 && r.mode == 1 && r.boost == 0 && r.alr == 0
            && r.g_in == 1.0 && r.g_out == 1.0 && r.knee == 1.0 && r.dith == 0 && r.th >= 0.003981 && r.th < 1.0)
          (builtins.attrNames limRecord.instances); }
    { name = "every speaker channel conv -> delay -> gain -> scrub -> limiter -> backstop clamp -> out (limiter r4, F-348 C5, F-632 AE r2)"; ok =
        lib.all (ch: let p = limChains.${ch}; in
            hasLink "conv_${ch}:Out" "delay_${ch}:In" && hasLink "delay_${ch}:Out" "gain_${ch}:In"
            && !(hasLink "conv_${ch}:Out" "gain_${ch}:In")
            && countIn ''output = "conv_${ch}:Out"'' convCode == 1 && countIn ''input = "gain_${ch}:In"'' convCode == 1
            && hasLink "gain_${ch}:Out" "scrub_${ch}:In" && hasLink "scrub_${ch}:Out" (builtins.head p)
            && hasLink (lib.last p) "clamp_${ch}:In" && lib.hasInfix ''"clamp_${ch}:Out"'' convCode
            && countIn ''input = "clamp_${ch}:In"'' convCode == 1 && countIn ''output = "gain_${ch}:Out"'' convCode == 1)
          (builtins.attrNames limChains)
        && !(lib.hasInfix ''"gain_left_hp:Out" "gain_right_hp:Out"'' convCode); }
    { name = "speaker delays = the record: builtin delay, max-delay, boot Delay (s) 0, Feedback/Feedforward 0 (F-348 C5, AE 2e316366)"; ok =
        lib.all (ch: let r = limRecord.delays."delay_${ch}" or null; m = delayCtl ch; in
            r != null && m != null && m.maxDelay == r.max_delay_s && r.max_delay_s == 0.05
            && m.ctl == { "Delay (s)" = r."Delay (s)"; Feedback = r.Feedback; Feedforward = r.Feedforward; }
            && r."Delay (s)" == 0 && r.Feedback == 0 && r.Feedforward == 0)
          (builtins.attrNames limChains)
        && builtins.attrNames (limRecord.delays or {}) == map (ch: "delay_${ch}") (builtins.attrNames limChains); }
    { name = "the record's cap selector + one amp_clip_cap per speaker channel (F-348 add-3)"; ok =
        builtins.elem (limRecord.cap_source or "") [ "amp_chain" "shipped_speakers" ]
        && builtins.attrNames (limRecord.caps or {}) == builtins.attrNames limChains
        && lib.all (ch: let k = limRecord.caps.${ch}; in
            k.amp_clip_cap > 0 && k.shipped_ceiling > 0 && k.shipped_ceiling <= k.amp_clip_cap)
          (builtins.attrNames limChains); }
    { name = "backstop clamps = the record (limiter th + 0.5 dB), symmetric (limiter r4)"; ok =
        lib.all (ch: let m = clampMax ch; in m != null && m.max == limRecord.backstop."clamp_${ch}" && m.min == -m.max)
          (builtins.attrNames limChains); }
    { name = "GM gets the shipped limiter record + the coefficient store (the gate guard, G1/G2), never --no-limiter-guard (F-348 AE N1)"; ok =
        lib.hasInfix (noCtx " --limiter-record ${../../configs/pipewire/limiter-record.json}") (noCtx gm)
        && lib.hasInfix " --coeffs-dir ${c.mugge.coeffs.dir} --coeffs-loaded ${c.mugge.coeffs.loadedMarker}" (noCtx gm)
        && !(lib.hasInfix "--no-limiter-guard" (noCtx gm)); }
    { name = "record FIR shas = the seed set (AE D4), the seed meta carries the record's f_max (Arch G2)"; ok =
        lib.all (n: limRecord.fir_sha256.${n} == f581AeShas.${n}) (lib.take 4 f581Names)
        && lib.hasInfix (builtins.toJSON (lib.mapAttrs (_: e: e.f_max_hz) limRecord.slots)) (c.mugge.coeffs.prepare.text or ""); }
    { name = "PipeWire carries the F-626 NaN -> 0 output-conversion patch (a version bump must not drop it)"; ok =
        builtins.any (p: lib.hasSuffix "pipewire-ftoi-nan.patch" (toString p))
          (c.services.pipewire.package.patches or [ ]); }
    { name = "the PipeWire patch in use carries the F-632 clamp and FTOI non-finite -> 0 bit test (clamp_run, fmt-ops.h, defs.h; AE r2, Arch 011d20a6)"; ok = let
        nan = builtins.filter (p: lib.hasSuffix "pipewire-ftoi-nan.patch" (toString p))
          (c.services.pipewire.package.patches or [ ]); in
        builtins.length nan == 1
        && lib.hasInfix "+\t\t\tout[n] = SPA_CLAMPF(spa_f32_nonfinite_to_zero(in[n]), min, max);"
             (builtins.readFile (builtins.head nan))
        # Arch 011d20a6: a bit test, not isnan/isfinite (-Ofast folds those).
        && lib.hasInfix "+\treturn (bits & 0x7f800000u) == 0x7f800000u ? 0.0f : v;" (builtins.readFile (builtins.head nan))
        && lib.hasInfix "spa_f32_nonfinite_to_zero(v) * (scale)" (builtins.readFile (builtins.head nan)); }
    { name = "the backstop clamp is the LAST stage on every speaker channel: nothing linked after it, it is the conf output (F-632, AE)"; ok =
        lib.all (ch: countIn ''output = "clamp_${ch}:Out"'' convCode == 0
            && countIn ''"clamp_${ch}:Out"'' convCode == 1)
          (builtins.attrNames limChains)
        && lib.hasInfix ''outputs = [ "clamp_left_hp:Out" "clamp_right_hp:Out" "clamp_sub1_lp:Out" "clamp_sub2_lp:Out"'' convCode; }
    { name = "a NaN scrub (patched builtin clamp, wide +-100 = the builtin clamp's control range) sits between gain and limiter on every speaker channel (F-632, AE r2 89904a37; F-642 range)"; ok =
        lib.all (ch: hasLink "gain_${ch}:Out" "scrub_${ch}:In"
            && countIn ''output = "scrub_${ch}:Out"'' convCode == 1
            && hasLink "scrub_${ch}:Out" (builtins.head limChains.${ch})
            && !(hasLink "gain_${ch}:Out" (builtins.head limChains.${ch}))
            && countIn ''name = scrub_${ch} label = clamp control = { "Min" = -100.0 "Max" = 100.0 }'' convCode == 1)
          (builtins.attrNames limChains)
        && countIn "name = scrub_" convCode == 12; }
    { name = "an input scrub (patched builtin clamp, wide +-100 = the builtin clamp's control range) in front of each of the 8 convolvers; the chain inputs are exactly the 8 input scrubs (F-642, AE 46edc602)"; ok =
        let chs = [ "left_hp" "right_hp" "sub1_lp" "sub2_lp" "hp_l" "hp_r" "iem_l" "iem_r" ]; in
        lib.all (ch: hasLink "scrub_in_${ch}:Out" "conv_${ch}:In"
            && countIn ''input = "conv_${ch}:In"'' convCode == 1
            && countIn ''output = "scrub_in_${ch}:Out"'' convCode == 1
            && countIn ''name = scrub_in_${ch} label = clamp control = { "Min" = -100.0 "Max" = 100.0 }'' convCode == 1)
          chs
        && countIn "name = scrub_in_" convCode == 8
        && lib.hasInfix ("inputs = [ " + lib.concatMapStringsSep " " (ch: ''"scrub_in_${ch}:In"'') chs + " ]") convCode; }
    { name = "a backstop clamp is the LAST stage on ALL 8 channels; HP/IEM clamps at +-1.0 (F-632, AE 6cebac8e)"; ok =
        lib.all (ch: countIn ''output = "clamp_${ch}:Out"'' convCode == 0
            && countIn ''"clamp_${ch}:Out"'' convCode == 1
            && countIn ''output = "gain_${ch}:Out" input = "clamp_${ch}:In"'' convCode == 1
            && countIn ''name = clamp_${ch} label = clamp control = { "Min" = -1.0 "Max" = 1.0 }'' convCode == 1)
          [ "hp_l" "hp_r" "iem_l" "iem_r" ]
        && lib.hasInfix (''outputs = [ "clamp_left_hp:Out" "clamp_right_hp:Out" "clamp_sub1_lp:Out" "clamp_sub2_lp:Out" ''
             + ''"clamp_hp_l:Out" "clamp_hp_r:Out" "clamp_iem_l:Out" "clamp_iem_r:Out" ]'') convCode; }
    { name = "PipeWire gets the LSP plugins (extraLv2Packages -> LV2_PATH)"; ok =
        builtins.any (p: (p.pname or "") == "lsp-plugins") c.services.pipewire.extraLv2Packages
        && lib.hasSuffix "/lib/lv2" lv2; }
  ];

  # F-587 part 2 (worker-6 4931e602 on ws/A-2-f587-units, Arch r2 item 2):
  # the bridges, signal-gen and Mixxx follow PipeWire (bindsTo + partOf), and
  # the bridges + signal-gen are started with it (wantedBy), so the meters come
  # back after a PipeWire restart (F-579).
  f587Units = c: lib.filterAttrs (n: _: lib.hasPrefix "pcm-bridge-" n || lib.hasPrefix "level-bridge-" n
      || n == "pi4audio-signal-gen") c.systemd.user.services;
  pwIn = u: attr: builtins.elem "pipewire.service" (u.${attr} or [ ]);
  f587UnitChecks = c: let mx = c.systemd.user.services.mixxx or null; in [
    { name = "bridges + signal-gen: pipewire.service in bindsTo, partOf and wantedBy (F-587, F-579)"; ok =
        builtins.length (builtins.attrNames (f587Units c)) >= 6
        && lib.all (u: pwIn u "bindsTo" && pwIn u "partOf" && pwIn u "wantedBy") (builtins.attrValues (f587Units c)); }
    { name = "Mixxx (when enabled): pipewire.service in bindsTo and partOf (F-587)"; ok =
        mx == null || !(mx.enable or true) || (pwIn mx "bindsTo" && pwIn mx "partOf"); }
  ];

  # F-587 (Arch r2): the convolver output is not passive; the speaker path
  # must run without a meter bridge pulling on it.
  f587Checks = [
    { name = "convolver output not passive (F-587)"; ok = !(lib.hasInfix "node.passive" convCode); }
  ];

  f551Checks = c: [
    { name = "WP linking off: exact feature list in 56-mugge-no-wp-linking (F-551)"; ok = wpNoLinkCode == wpNoLinkExpected; }
    { name = "56-mugge-no-wp-linking.conf deployed (F-551)"; ok = wpDeploys c "56-mugge-no-wp-linking.conf"; }
    { name = "no other WP fragment touches policy.standard/linking or the six re-required parts (F-551 R4)"; ok = wpOthersClean; }
    { name = "no 90-no-auto-link.conf in the repo or the WP package (F-551 R4)"; ok =
        !(builtins.pathExists (wpDir + "/90-no-auto-link.conf")) && !(wpDeploys c "90-no-auto-link.conf"); }
    { name = "55-mugge-no-bypass kept as second layer (F-551)"; ok = wpDeploys c "55-mugge-no-bypass.conf"; }
    { name = "null default sink: support.null-audio-sink, top priority.session 3000 (F-551)"; ok = nullSinkOk; }
    { name = "22-mugge-null-default.conf deployed (F-551)"; ok = pwDeploys c "22-mugge-null-default.conf"; }
  ];

  # The bootstrap does not import the audio modules, so the option may be absent.
  noIrqPrioUnit = c: !((c.mugge.audio or { }) ? usbIrqPrio && (irqPrio c).enable)
    && !(c.systemd.services ? usb-audio-irq-prio);

  # F-465: GM and the web UI read one packaged venues dir from the store,
  # and no unit arms a default venue (AE 013d2fa8 (B)3).
  gmUnit = c: c.systemd.user.services.pi4audio-graph-manager;
  webUnit = c: c.systemd.user.services.pi4-audio-webui;
  venuesPrefix = "PI4AUDIO_VENUES_DIR=";
  gmVenuesEnv = c: builtins.filter (e: lib.hasPrefix venuesPrefix e)
    (lib.toList (gmUnit c).serviceConfig.Environment);
  gmVenuesDir = c: lib.removePrefix venuesPrefix (builtins.head (gmVenuesEnv c));
  # F-548: the 443 redirect is exactly the one prerouting rule, in an inet table.
  webui443 = c: let t = c.networking.nftables.tables.mugge-webui-443 or null; in t != null && t.family == "inet"
    && builtins.match ".*type nat hook prerouting priority dstnat; policy accept;[[:space:]]+tcp dport 443 redirect to :8080[[:space:]]+}.*" t.content != null
    && builtins.length (lib.splitString "redirect" t.content) == 2;
  pcmChannelsMatch = c: let i = c.services.pi4audio.pcm-bridge.instances; in
    ((webUnit c).environment.PI4AUDIO_PCM_CHANNELS or "") == toString i.monitor.channels
    && i.monitor.channels == i.capture-usb.channels;
  # F-535: the Pi 5 trusts mugge.cachix.org (joint Architect + SecSpec ruling).
  # The mugge key is read from flake.nix's nixConfig, the single literal.
  flakeNixConfig = (import ../../flake.nix).nixConfig;
  muggeUrl = "https://mugge.cachix.org";
  muggeKey = builtins.head flakeNixConfig.extra-trusted-public-keys;
  nixosUrl = "https://cache.nixos.org/";
  nixosKey = "cache.nixos.org-1:6NCHdD59X431o0gWypbMrAURkbJ16ZPMQFGspcDShjY=";
  # Exactly these two substituters (nixos.org first) and these two keys.
  cacheListsOk = subs: keys: subs == [ nixosUrl muggeUrl ] && keys == [ nixosKey muggeKey ];
  ns = c: c.nix.settings;
  cacheOk = c: cacheListsOk (ns c).substituters (ns c).trusted-public-keys;
  # No mugge entry in any substituter or key list.
  noMugge = c: !builtins.any (lib.hasInfix "mugge")
    ((ns c).substituters ++ (ns c).trusted-public-keys
      ++ ((ns c).trusted-substituters or [ ]) ++ ((ns c).extra-substituters or [ ])
      ++ ((ns c).extra-trusted-public-keys or [ ]));
  # No cache credentials: no netrc, no access tokens, no cachix/netrc files in /etc.
  noCacheCreds = c: !((ns c) ? netrc-file) && !((ns c) ? access-tokens)
    && !builtins.any (n: lib.hasInfix "cachix" n || lib.hasInfix "netrc" n)
      (builtins.attrNames c.environment.etc);
  # No widening past "exactly two": no trusted-substituters, extra-substituters
  # or extra-trusted-public-keys at all.
  noExtraTrust = c: ((ns c).trusted-substituters or [ ]) == [ ]
    && ((ns c).extra-substituters or [ ]) == [ ]
    && ((ns c).extra-trusted-public-keys or [ ]) == [ ];
  # Minimal synthetic configs for the negative self-tests.
  fakeConf = { settings ? { }, etc ? { } }: {
    nix.settings = { substituters = [ nixosUrl ]; trusted-public-keys = [ nixosKey ]; } // settings;
    environment.etc = etc;
  };
  cacheSelfTest = [
    { name = "F-535 flake nixConfig has exactly the mugge substituter and key"; ok =
        flakeNixConfig.extra-substituters == [ muggeUrl ]
        && builtins.length flakeNixConfig.extra-trusted-public-keys == 1
        && lib.hasPrefix "mugge.cachix.org-1:" muggeKey; }
    { name = "F-535 guard rejects a third substituter"; ok =
        !cacheListsOk [ nixosUrl muggeUrl "https://evil.example" ] [ nixosKey muggeKey ]; }
    { name = "F-535 guard rejects a wrong mugge key"; ok =
        !cacheListsOk [ nixosUrl muggeUrl ] [ nixosKey "mugge.cachix.org-1:AAAA" ]; }
    { name = "F-535 guard rejects a swapped substituter order"; ok =
        !cacheListsOk [ muggeUrl nixosUrl ] [ nixosKey muggeKey ]; }
    { name = "F-535 guard accepts the ruled lists"; ok = cacheListsOk [ nixosUrl muggeUrl ] [ nixosKey muggeKey ]; }
    { name = "F-535 noMugge accepts a clean config"; ok = noMugge (fakeConf { }); }
    { name = "F-535 noMugge rejects a mugge extra-substituter"; ok = !noMugge (fakeConf { settings.extra-substituters = [ muggeUrl ]; }); }
    { name = "F-535 noMugge rejects a mugge trusted key"; ok = !noMugge (fakeConf { settings.trusted-public-keys = [ nixosKey muggeKey ]; }); }
    { name = "F-535 noCacheCreds accepts a clean config"; ok = noCacheCreds (fakeConf { }); }
    { name = "F-535 noCacheCreds rejects netrc-file"; ok = !noCacheCreds (fakeConf { settings.netrc-file = "/etc/nix/netrc"; }); }
    { name = "F-535 noCacheCreds rejects a cachix file in /etc"; ok = !noCacheCreds (fakeConf { etc."cachix/cachix.dhall".text = ""; }); }
    { name = "F-535 noExtraTrust accepts a clean config"; ok = noExtraTrust (fakeConf { }); }
    { name = "F-535 noExtraTrust rejects trusted-substituters"; ok = !noExtraTrust (fakeConf { settings.trusted-substituters = [ muggeUrl ]; }); }
    { name = "F-535 noExtraTrust rejects extra-trusted-public-keys"; ok = !noExtraTrust (fakeConf { settings.extra-trusted-public-keys = [ muggeKey ]; }); }
  ];

  venueFile = "home-lab-chn50p-ultimax-knobs-up.yml";
  unitText = c: name: c.systemd.user.units."${name}.service".text;
  venues = c: [
    { name = "GM unit sets PI4AUDIO_VENUES_DIR exactly once (F-465)"; ok = builtins.length (gmVenuesEnv c) == 1; }
    { name = "GM venues dir is in the store (F-465)"; ok = lib.hasPrefix builtins.storeDir (gmVenuesDir c); }
    { name = "web UI uses the GM venues dir (F-465)"; ok = ((webUnit c).environment.PI4AUDIO_VENUES_DIR or null) == gmVenuesDir c; }
    { name = "venues dir not empty (F-465)"; ok = builtins.readDir (gmVenuesDir c) != { }; }
    { name = "foh-passthrough and local-demo not packaged (US-183, AE B1)"; ok =
        !builtins.any (f: builtins.pathExists "${gmVenuesDir c}/${f}") [ "foh-passthrough.yml" "local-demo.yml" ]; }
    { name = "${venueFile} packaged as committed (F-465)"; ok = builtins.pathExists "${gmVenuesDir c}/${venueFile}"
        && builtins.hashFile "sha256" "${gmVenuesDir c}/${venueFile}"
          == builtins.hashFile "sha256" ../../configs/venues/${venueFile}; }
    { name = "no PI4AUDIO_DEFAULT_VENUE in GM or web UI unit (F-465)"; ok =
        !builtins.any (n: lib.hasInfix "PI4AUDIO_DEFAULT_VENUE" (unitText c n)) [ "pi4audio-graph-manager" "pi4-audio-webui" ]; }
  ];

  pi4 = conf:
    let c = cfg conf; in map (a: check conf a.name a.ok) ([
      { name = "board is pi4"; ok = c.mugge.board.name == "pi4"; }
      { name = "no Mixxx autostart on the Pi 4 (US-183 is Pi 5 only)"; ok = !c.mugge.dj.autostart.enable && noMixxxAutostart c; }
      { name = "no mugge.pi5 options (GL tools option is pi5 only, 6f394d52)"; ok = !(c.mugge ? pi5); }
      { name = "PREEMPT_RT kernel variant"; ok = c.mugge.board.kernel.variant == "rt"; }
      { name = "kernel 6.12.62 with PREEMPT_RT=y"; ok = isRtKernel c; }
      { name = "NVMe stripped (US-114)"; ok = !c.mugge.board.kernel.keepNvme && kconf c "BLK_DEV_NVME" == "n"; }
      { name = "NVMe-oF stripped (F-366)"; ok = nvmeFabricsStripped c; }
      { name = "U-Boot/extlinux boot"; ok = c.boot.loader.generic-extlinux-compatible.enable; }
      { name = "no external bootloader hook"; ok = !c.boot.loader.external.enable; }
      { name = "5900/8080 open (allowlist is a follow-up)"; ok = builtins.elem 8080 (tcpPorts c) && builtins.elem 5900 (tcpPorts c); }
      { name = "US-156 lab route present"; ok = hasUs156Route c; }
      { name = "PipeWire enabled"; ok = c.services.pipewire.enable; }
      { name = "module-rt direct, RTKit off (F-358)"; ok = rtDirect c; }
      { name = "no ALSA card-block rule (Pi 4 follow-up)"; ok = !hasCardBlock c; }
      { name = "no mugge cache entry (F-535: Pi 5 only)"; ok = noMugge c; }
    ] ++ rtPi4Checks c ++ f551Checks c ++ d087Checks c ++ f566Checks c ++ f581Checks c ++ f587Checks ++ f587UnitChecks c ++ limiterChecks c ++ venues c);

  pi5Common = conf: c: [
    { name = "board is pi5"; ok = c.mugge.board.name == "pi5"; }
    { name = "NVMe kept"; ok = c.mugge.board.kernel.keepNvme; }
    { name = "external bootloader hook"; ok = c.boot.loader.external.enable; }
    { name = "hook is exactly exec pi5PruneGens <fixed paths> \"$@\" (AC2a check target, SO1)"; ok = hookRunsPrune c; }
    { name = "no extlinux"; ok = !c.boot.loader.generic-extlinux-compatible.enable; }
    { name = "no grub"; ok = !c.boot.loader.grub.enable; }
    { name = "no NixOS DT overlays"; ok = c.hardware.deviceTree.overlays == [ ]; }
    { name = "/boot/firmware mounted at boot (F-289)"; ok = !hasNoauto c; }
    { name = "no US-156 lab route"; ok = !hasUs156Route c; }
    { name = "networkd DHCP matched on driver"; ok = c.systemd.network.networks."10-wired".matchConfig.Driver == "macb"; }
    # Owner ruling 2026-10-24 ("web ui stays open! vnc is not needed right
    # now"); F-037 accepted risk. The allowlist moved to the backlog.
    { name = "UI allowlist disabled (cannot block 8080)"; ok = !c.mugge.firewall.uiAllowlist.enable; }
    { name = "VNC disabled"; ok = !c.mugge.vnc.enable; }
    { name = "no wayvnc unit or package"; ok = !(c.systemd.user.services ? wayvnc) && !(c.systemd.services ? wayvnc)
        && !builtins.any (p: lib.hasPrefix "wayvnc" (p.pname or p.name or "")) c.environment.systemPackages; }
    { name = "5900 not opened by any port list or range"; ok = !(tcpOpen c 5900); }
    { name = "4001/4002/9100 not opened (localhost only)"; ok = !builtins.any (tcpOpen c) [ 4001 4002 9100 ]; }
    { name = "HiFiBerry modules blacklisted"; ok = lib.all (m: builtins.elem m c.boot.blacklistedKernelModules) hifiberryModules; }
    { name = "config.txt force_eeprom_read=0"; ok = builtins.elem "force_eeprom_read=0" (txtLines c); }
    { name = "config.txt has no HiFiBerry overlay"; ok = !builtins.any (l: builtins.match "dtoverlay=.*(hifiberry|pcm512).*" l != null) (txtLines c); }
    { name = "immutable users"; ok = !c.users.mutableUsers; }
    { name = "no account with a password"; ok = withPassword c == { }; }
    { name = "firewall and nftables enabled"; ok = firewalled c; }
    { name = "disable-bt-pi5 in config.txt"; ok = lib.hasInfix "dtoverlay=disable-bt-pi5" (configTxt c); }
    { name = "kernel class paths <= KERNEL_CLASS_MAX (US-172 R1)"; ok = kernelFits c (configTxt c); }
    { name = "overlay class paths <= OVERLAY_CLASS_MAX (US-172 R1)"; ok = overlayFits c (configTxt c); }
    { name = "config.txt ends with os_prefix= and exactly one newline (03f33254)"; ok = endsWithPrefix (configTxt c); }
    { name = "no root authorized_keys"; ok = rootKeys c == [ ] && c.users.users.root.openssh.authorizedKeys.keyFiles == [ ]; }
    { name = "PermitRootLogin no"; ok = (ssh c).PermitRootLogin == "no"; }
    { name = "no password authentication"; ok = !(ssh c).PasswordAuthentication; }
    { name = "no keyboard-interactive authentication"; ok = !(ssh c).KbdInteractiveAuthentication; }
    { name = "configurationRevision set"; ok = c.system.configurationRevision != null; }
    { name = "substituters + keys exactly nixos.org then mugge (F-535)"; ok = cacheOk c; }
    { name = "require-sigs true (F-535)"; ok = (ns c).require-sigs; }
    { name = "no cache credentials on the Pi (F-535)"; ok = noCacheCreds c; }
    { name = "no trusted-/extra-substituters or extra keys (F-535)"; ok = noExtraTrust c; }
  ];

  pi5Bootstrap = conf:
    let c = cfg conf; in map (a: check conf a.name a.ok) (pi5Common conf c ++ [
      { name = "cached nixpkgs kernel"; ok = (kernel c).outPath == cachedKernel.outPath; }
      { name = "no FIX-1 IRQ-thread unit without the audio stack (F-549)"; ok = noIrqPrioUnit c; }
      { name = "bootstrap.minimal set"; ok = c.mugge.bootstrap.minimal; }
      { name = "no audio stack"; ok = !c.services.pipewire.enable; }
      { name = "no audio/display units"; ok = audioUnits c == [ ]; }
      { name = "no vc4-kms overlay"; ok = !hasVc4 c; }
      { name = "8080 not opened (no web UI)"; ok = !(tcpOpen c 8080); }
      { name = "TCP inbound exactly [22]"; ok = allTcpPorts c == [ 22 ] && allTcpRanges c == [ ]; }
      { name = "no 443 redirect table (no web UI, F-548)"; ok = !(c.networking.nftables.tables ? mugge-webui-443); }
      # Architect 188a1b93: the option follows bootstrap.minimal.
      { name = "GL tools off in the bootstrap: none of glmark2, mesa-demos, grim (188a1b93)";
        ok = !c.mugge.pi5.glDiagnostics.enable && hasNoGl c; }
    ]);

  # off: the same configuration with the GL tools option off.
  pi5Full = conf:
    let c = cfg conf; off = glOff conf; in map (a: check conf a.name a.ok) (pi5Common conf c ++ [
      { name = "PREEMPT_RT kernel variant"; ok = c.mugge.board.kernel.variant == "rt"; }
      { name = "kernel 6.12.62 with PREEMPT_RT=y"; ok = isRtKernel c; }
      { name = "NVMe-oF stripped (F-366)"; ok = nvmeFabricsStripped c; }
      { name = "local NVMe not stripped"; ok = kconf c "BLK_DEV_NVME" == null; }
      { name = "bootstrap.minimal unset"; ok = !c.mugge.bootstrap.minimal; }
      { name = "vc4-kms overlay with noaudio"; ok = vc4Noaudio (configTxt c); }
      { name = "dtparam=audio=off present"; ok = audioOff (configTxt c); }
      { name = "dtparam=audio=off directly after the vc4 overlay (US-172)"; ok = audioOffAfterVc4 (configTxt c); }
      { name = "GL tools option on by default outside the bootstrap (6f394d52, 188a1b93)"; ok = c.mugge.pi5.glDiagnostics.enable; }
      { name = "GL tools on: glmark2, mesa-demos, grim in systemPackages (G1)"; ok = hasAllGl c; }
      { name = "GL tools off: none of them in systemPackages (G1)"; ok = !off.mugge.pi5.glDiagnostics.enable && hasNoGl off; }
      { name = "GL tools on/off: same services, user services, users, groups (G2)"; ok = unitsAndAccounts c == unitsAndAccounts off; }
      { name = "GL tools on/off: same config.txt and kernel drv (G3)"; ok = configTxt c == configTxt off
          && (kernel c).drvPath == (kernel off).drvPath; }
      { name = "glmark2 builds glmark2-es2-wayland (G4, eval)"; ok = glmark2Es2Wayland c; }
    ] ++ negativeChecks c ++ [
      { name = "greetd skipped without a DRM card (F-367)"; ok = c.systemd.services.greetd.unitConfig.ConditionPathExistsGlob == "/dev/dri/card*"; }
      { name = "greetd started by the vc4 DRM card (US-172 AC8)"; ok = greetdOnVc4 c; }
      { name = "greetd started only by the udev rule (US-172 AC8)"; ok = c.systemd.services.greetd.wantedBy == [ ] && c.systemd.services.greetd.aliases == [ ]; }
      { name = "PipeWire enabled"; ok = c.services.pipewire.enable; }
      { name = "module-rt direct, RTKit off (F-358)"; ok = rtDirect c; }
      { name = "WirePlumber disables other ALSA cards"; ok = hasCardBlock c; }
      { name = "Mixxx autostart: mixxx + mixxx-preseed user units, started by labwc (US-183 AC1)"; ok = c.mugge.dj.autostart.enable && hasMixxxAutostart c; }
      { name = "8080 open on the LAN (owner ruling, F-037)"; ok = builtins.elem 8080 (tcpPorts c); }
      { name = "TCP inbound exactly [22 443 8080] (F-548)"; ok = lib.sort lib.lessThan (allTcpPorts c) == [ 22 443 8080 ] && allTcpRanges c == [ ]; }
      { name = "443 -> 8080 redirect: inet table, prerouting nat, inbound only (F-548)"; ok = webui443 c; }
      { name = "web UI PCM channels == both pcm-bridge instances (F-548)"; ok = pcmChannelsMatch c; }
      { name = "web UI passkey origins cover 443 and 8080 (F-548)"; ok =
          ((webUnit c).environment.PI4AUDIO_RP_ORIGIN or "") == "https://mugge.local,https://mugge.local:8080"; }
    ] ++ rtPi5Checks c ++ f551Checks c ++ d087Checks c ++ f566Checks c ++ f581Checks c ++ f587Checks ++ f587UnitChecks c ++ limiterChecks c ++ venues c);

  installer = conf:
    let c = cfg conf; in map (a: check conf a.name a.ok) [
      { name = "board is pi5"; ok = c.mugge.board.name == "pi5"; }
      # Without the kexec phase nixos-anywhere connects as root@ (installer.nix).
      { name = "PermitRootLogin prohibit-password"; ok = (ssh c).PermitRootLogin == "prohibit-password"; }
      { name = "root keys are exactly the ela keys"; ok = rootKeys c == c.users.users.ela.openssh.authorizedKeys.keys
          && rootKeys c != [ ] && c.users.users.root.openssh.authorizedKeys.keyFiles == [ ]; }
      { name = "root locked for passwords"; ok = c.users.users.root.hashedPassword == "!"; }
      { name = "no password authentication"; ok = !(ssh c).PasswordAuthentication; }
      { name = "no keyboard-interactive authentication"; ok = !(ssh c).KbdInteractiveAuthentication; }
      { name = "no account with a password"; ok = withPassword c == { }; }
      { name = "firewall enabled"; ok = (fw c).enable; }
      { name = "only SSH inbound (TCP)"; ok = allTcpPorts c == [ 22 ] && allTcpRanges c == [ ]; }
      { name = "no UDP inbound"; ok = allUdp c == [ ]; }
      { name = "no audio stack"; ok = !c.services.pipewire.enable; }
      { name = "no mugge cache entry (F-535: installer unchanged)"; ok = noMugge c; }
    ];

  results = pi4 "mugge" ++ pi4 "mugge-deploy"
    ++ pi5Bootstrap "mugge-pi5-bootstrap" ++ pi5Full "mugge-pi5-deploy"
    ++ installer "pi5-installer"
    ++ map (a: check "flake" a.name a.ok) cacheSelfTest;
in
pkgs.writeText "board-guard" (lib.concatStringsSep "\n" results + "\n")
