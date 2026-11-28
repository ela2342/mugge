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

  # The hook text calls the exact store path the pi5-prune-gens check runs.
  # Context is dropped only for the string comparison.
  hookRunsPrune = c: lib.hasInfix
    (builtins.unsafeDiscardStringContext "${c.system.build.pi5PruneGens} ")
    (builtins.unsafeDiscardStringContext c.boot.loader.external.installHook.text);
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
  txtLines = c: lib.splitString "\n" (configTxt c);
  hasVc4 = c: lib.hasInfix "dtoverlay=vc4-kms-v3d-pi5" (configTxt c);
  # Audio, display and remote-desktop units the bootstrap must not have.
  audioUnitRe = ".*(pipewire|wireplumber|filter-chain|level-bridge|pcm-bridge|pi4audio|pi4-audio|wayvnc|labwc).*";
  audioUnits = c: builtins.filter (n: builtins.match audioUnitRe n != null)
    (builtins.attrNames c.systemd.services ++ builtins.attrNames c.systemd.user.services);
  # Matches the package name only; the rule content is reviewed in
  # configs/wireplumber/54-disable-other-alsa-cards.conf.
  hasCardBlock = c: builtins.any (p: lib.hasInfix "wireplumber-block-cards" p.name)
    c.services.pipewire.wireplumber.configPackages;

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

  # F-465: GM and the web UI read one packaged venues dir from the store,
  # and no unit arms a default venue (AE 013d2fa8 (B)3).
  gmUnit = c: c.systemd.user.services.pi4audio-graph-manager;
  webUnit = c: c.systemd.user.services.pi4-audio-webui;
  venuesPrefix = "PI4AUDIO_VENUES_DIR=";
  gmVenuesEnv = c: builtins.filter (e: lib.hasPrefix venuesPrefix e)
    (lib.toList (gmUnit c).serviceConfig.Environment);
  gmVenuesDir = c: lib.removePrefix venuesPrefix (builtins.head (gmVenuesEnv c));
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

  venueFile = "home-lab-chn50p-ultimax.yml";
  unitText = c: name: c.systemd.user.units."${name}.service".text;
  venues = c: [
    { name = "GM unit sets PI4AUDIO_VENUES_DIR exactly once (F-465)"; ok = builtins.length (gmVenuesEnv c) == 1; }
    { name = "GM venues dir is in the store (F-465)"; ok = lib.hasPrefix builtins.storeDir (gmVenuesDir c); }
    { name = "web UI uses the GM venues dir (F-465)"; ok = ((webUnit c).environment.PI4AUDIO_VENUES_DIR or null) == gmVenuesDir c; }
    { name = "venues dir not empty (F-465)"; ok = builtins.readDir (gmVenuesDir c) != { }; }
    { name = "${venueFile} packaged as committed (F-465)"; ok = builtins.pathExists "${gmVenuesDir c}/${venueFile}"
        && builtins.hashFile "sha256" "${gmVenuesDir c}/${venueFile}"
          == builtins.hashFile "sha256" ../../configs/venues/${venueFile}; }
    { name = "no PI4AUDIO_DEFAULT_VENUE in GM or web UI unit (F-465)"; ok =
        !builtins.any (n: lib.hasInfix "PI4AUDIO_DEFAULT_VENUE" (unitText c n)) [ "pi4audio-graph-manager" "pi4-audio-webui" ]; }
  ];

  pi4 = conf:
    let c = cfg conf; in map (a: check conf a.name a.ok) ([
      { name = "board is pi4"; ok = c.mugge.board.name == "pi4"; }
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
    ] ++ venues c);

  pi5Common = conf: c: [
    { name = "board is pi5"; ok = c.mugge.board.name == "pi5"; }
    { name = "NVMe kept"; ok = c.mugge.board.kernel.keepNvme; }
    { name = "external bootloader hook"; ok = c.boot.loader.external.enable; }
    { name = "hook runs pi5PruneGens (AC2a check target)"; ok = hookRunsPrune c; }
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
      { name = "bootstrap.minimal set"; ok = c.mugge.bootstrap.minimal; }
      { name = "no audio stack"; ok = !c.services.pipewire.enable; }
      { name = "no audio/display units"; ok = audioUnits c == [ ]; }
      { name = "no vc4-kms overlay"; ok = !hasVc4 c; }
      { name = "8080 not opened (no web UI)"; ok = !(tcpOpen c 8080); }
      { name = "TCP inbound exactly [22]"; ok = allTcpPorts c == [ 22 ] && allTcpRanges c == [ ]; }
    ]);

  pi5Full = conf:
    let c = cfg conf; in map (a: check conf a.name a.ok) (pi5Common conf c ++ [
      { name = "PREEMPT_RT kernel variant"; ok = c.mugge.board.kernel.variant == "rt"; }
      { name = "kernel 6.12.62 with PREEMPT_RT=y"; ok = isRtKernel c; }
      { name = "NVMe-oF stripped (F-366)"; ok = nvmeFabricsStripped c; }
      { name = "local NVMe not stripped"; ok = kconf c "BLK_DEV_NVME" == null; }
      { name = "bootstrap.minimal unset"; ok = !c.mugge.bootstrap.minimal; }
      { name = "vc4-kms overlay with noaudio"; ok = lib.hasInfix "dtoverlay=vc4-kms-v3d-pi5,noaudio" (configTxt c); }
      { name = "PipeWire enabled"; ok = c.services.pipewire.enable; }
      { name = "module-rt direct, RTKit off (F-358)"; ok = rtDirect c; }
      { name = "WirePlumber disables other ALSA cards"; ok = hasCardBlock c; }
      { name = "8080 open on the LAN (owner ruling, F-037)"; ok = builtins.elem 8080 (tcpPorts c); }
      { name = "TCP inbound exactly [22 8080]"; ok = lib.sort lib.lessThan (allTcpPorts c) == [ 22 8080 ] && allTcpRanges c == [ ]; }
    ] ++ venues c);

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
