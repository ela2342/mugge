# HOWTO: NixOS Deployment and Upgrades

This guide covers initial installation and incremental upgrades of the
audio workstation's NixOS system. The flake has one configuration set per
board, and the procedures differ:

| Board | Status | Configurations | Sections |
|-------|--------|----------------|----------|
| Raspberry Pi 5 (`mugge`, `ela@192.168.178.89`) | Current deployment target since 2026-10-24 (US-163) | `mugge-pi5-bootstrap`, `mugge-pi5-deploy`, `pi5-installer` | [Section 8](#8-raspberry-pi-5) |
| Raspberry Pi 4B (`ela@192.168.178.185`) | Unreachable since 2026-10-24; configuration kept as the US-164 baseline | `mugge`, `mugge-deploy` | Sections 2-7 |

**Do not apply Sections 2-7 to the Pi 5.** The Pi 5 cannot use the kexec
install, has no U-Boot, and is deployed with `boot` plus an announced
reboot, not `switch`.

T-072-19a (US-072: NixOS Build), US-163 (Pi 5)


## 1. Prerequisites

- Nix with flakes enabled on the build host
- SSH access to the target Pi as user `ela` (key-based, passwordless sudo)
- The Pi must be network-reachable from the build host
- For nixos-anywhere: the Pi must be running some Linux with SSH access
  (DietPi, Raspberry Pi OS, or an existing NixOS install)


## 2. Initial Installation (nixos-anywhere, Pi 4B)

Use `nixos-anywhere` for the first NixOS install on a Pi that is currently
running another OS (e.g., DietPi, Raspberry Pi OS). This wipes the SD card,
repartitions it via disko, and installs NixOS.

**WARNING:** This is destructive. The entire SD card will be reformatted.
Back up any data on the Pi first.

**SAFETY:** The USBStreamer will lose its audio stream during the reboot.
Ensure amplifiers are OFF before proceeding. See `docs/operations/safety.md`.

```sh
# From the project root on the build host:
nix run github:nix-community/nixos-anywhere -- \
    --flake .#mugge-deploy \
    root@<target-host>
```

What nixos-anywhere does:
1. Boots a minimal NixOS installer via kexec on the target
2. Runs disko to partition the SD card (256M FAT32 firmware + ext4 root)
3. Installs the NixOS system closure
4. Runs activation scripts (including firmware population to /boot/firmware)
5. Reboots into the new NixOS system

After installation, run the smoke test to verify:

```sh
scp scripts/nixos-smoke-test.sh ela@<target-host>:/tmp/
ssh ela@<target-host> sudo bash /tmp/nixos-smoke-test.sh
```


## 3. Incremental Upgrades (nixos-rebuild, Pi 4B)

For ongoing updates after the initial NixOS installation, use `nixos-rebuild`.
This is the standard NixOS upgrade path: it builds the new system closure,
switches to it, and runs activation scripts. No repartitioning, no data loss.

```sh
# From the project root on the build host:
nix run nixpkgs#nixos-rebuild -- switch \
    --flake .#mugge-deploy \
    --target-host ela@<target-host> \
    --sudo
```

The `--sudo` flag runs activation commands via `sudo` on the
target. This works because user `ela` has passwordless sudo configured
in the NixOS config (`security.sudo.wheelNeedsPassword = false`). Root
SSH login is disabled for security (`PermitRootLogin = "no"`).

What nixos-rebuild does:
1. Evaluates the NixOS configuration on the build host
2. Builds all derivations (cross-compiled for aarch64-linux if building
   on x86_64, or natively if building on aarch64)
3. Copies the closure to the target via SSH
4. Activates the new system configuration on the target
5. Updates the bootloader (extlinux) to point at the new generation
6. Runs activation scripts (firmware update, tmpfiles, etc.)

**No reboot required** for most changes. The new configuration takes effect
immediately. Services are restarted as needed by NixOS's activation logic.

### When a reboot IS required

- Kernel changes (PREEMPT_RT version, kernel config)
- Boot firmware changes (config.txt, U-Boot)
- Changes to early-boot services

**SAFETY:** Warn the owner before rebooting. Amplifiers must be OFF.


## 4. Which Method to Use (Pi 4B)

| Scenario | Method | Command |
|----------|--------|---------|
| First install (non-NixOS Pi) | nixos-anywhere | `nix run github:nix-community/nixos-anywhere -- --flake .#mugge-deploy root@<ip>` |
| Incremental config/code change | nixos-rebuild | `nixos-rebuild switch --flake .#mugge-deploy --target-host ela@<ip> --use-remote-sudo` |
| Wipe and reinstall | nixos-anywhere | Same as first install |
| Kernel/firmware update | nixos-rebuild + reboot | `nixos-rebuild switch ...` then `ssh ela@<ip> sudo reboot` |

**Note:** `nixos-anywhere` requires root SSH on the **source** OS (before
NixOS is installed). After NixOS installation, root SSH is disabled —
all subsequent operations use `ela` with `--use-remote-sudo`.

**Always use `mugge-deploy`** (not `mugge`). The `mugge` configuration is
for building SD card images; `mugge-deploy` includes the disko partitioning
module needed for an installed system.


## 5. Build Host Options

### Building on the same architecture (aarch64)

If the build host is aarch64-linux (e.g., another Pi, an ARM cloud VM, or
the nix-builder), the build is native and straightforward.

### Cross-building from x86_64

If the build host is x86_64-linux, Nix will cross-compile for aarch64.
This requires either:

- **binfmt/QEMU:** `boot.binfmt.emulatedSystems = [ "aarch64-linux" ];`
  on the NixOS build host. Slower but works everywhere.
- **Remote builder:** Configure a remote aarch64-linux builder in
  `nix.buildMachines`. The build host offloads aarch64 builds to the
  remote machine.

The project's nix-builder (if available) handles this transparently.


## 6. Rollback (Pi 4B)

NixOS keeps previous generations. To roll back after a bad upgrade:

```sh
# On the Pi:
nixos-rebuild switch --rollback

# Or boot the previous generation via the bootloader menu
# (if using U-Boot with extlinux, select the previous entry)
```

To list available generations:

```sh
nix-env --list-generations --profile /nix/var/nix/profiles/system
```


## 7. Flake Input Updates

To update nixpkgs or other flake inputs (e.g., for PipeWire version bumps):

```sh
# Update all inputs
nix flake update

# Update only nixpkgs
nix flake update nixpkgs

# Then deploy (Pi 4B command; for the Pi 5 use Section 8.3)
nixos-rebuild switch --flake .#mugge-deploy --target-host ela@<ip> --use-remote-sudo
```

**PipeWire and WirePlumber** are pinned ahead of nixpkgs in `nix/pkgs/audio-pins.nix` (F-554), and the
system build in `nix/pkgs/pipewire-system.nix` adds two local patches: the US-112 convolver reload and
F-626 (`nix/patches/pipewire-ftoi-nan.patch`: a NaN sample is output as silence, not negative full scale;
with F-632 also in the builtin clamp, not a DC offset at the clamp limit).
A PipeWire bump changes the pin and keeps both patches; the `pipewire-ftoi-nan` flake check and its
board-guard row show whether the F-626 patch still applies. See
`docs/architecture/rt-audio-stack.md` Section 4, "The PipeWire build".

After updating inputs, run the full test suite before deploying:

```sh
nix run .#test-all
```


## 8. Raspberry Pi 5

The Pi 5 (hostname `mugge`) runs NixOS since 2026-10-24 (US-163). The full
record of the bootstrap, with raw output, is the lab note
[`US-163-pi5-bootstrap.md`](../../lab-notes/US-163-pi5-bootstrap.md).

**Image status:** bootstrap/dev image, **not gig-capable**. See
`docs/operations/safety.md`, "Pi 5 Platform Status", before connecting
anything to any Pi output.

**Decision record:** D-069 (Pi 5 platform baseline: board split, direct
firmware boot, deploy verb, target identity).

### 8.1 Target identity

| Property | Value |
|----------|-------|
| Address | `192.168.178.89` (DHCP lease pinned to the MAC); this IP is canonical |
| DNS alias | `mugge.lab.andreas.org` (LAN DNS `192.168.178.1` only; it does not resolve through VPN resolvers) |
| MAC | `88:a2:9e:8c:8d:4e` |
| SSH host key | ED25519 `SHA256:a5kILUyr7XhT3D5Vdm4Z0lBDtitGOW2gb33socC/xSE` |
| Login | `ela`, key-only, passwordless sudo; root login disabled |

Identify the Pi by host key plus MAC, not by IP. Every SSH connection uses a
pinned `known_hosts` file with `StrictHostKeyChecking=yes`; never
`accept-new`. If you connect by the DNS alias, map it to the same
`known_hosts` entry with `HostKeyAlias`.

### 8.2 Configurations

| Configuration | Purpose |
|---------------|---------|
| `pi5-installer` | RAM-only NixOS installer, booted once via firmware tryboot. Key-only root login for nixos-anywhere (owner-approved, installer only). |
| `mugge-pi5-bootstrap` | First install: cached non-RT nixpkgs kernel, no audio stack. |
| `mugge-pi5-deploy` | Production configuration: PREEMPT_RT 6.18.60 from Sprint B (#97; 6.12.62 before), `bcm2711_defconfig`, 4K pages, full audio stack. |

Builds run on the Mac's aarch64-linux builder (nix-darwin `linux-builder`).

GL self-test tools: the option `mugge.pi5.glDiagnostics.enable`
(`nix/nixos/boards/pi5/gl-diagnostics.nix`) adds `glmark2`, `mesa-demos`
(`eglinfo`) and `grim` to the system, as packages only (no services). It
is on by default, and off in `mugge-pi5-bootstrap`, which has no display
stack (US-172, architect 6f394d52).

Binary caches (F-535): both Pi 5 configurations fetch store paths from
`cache.nixos.org` first, then `mugge.cachix.org`, and accept only paths
signed by one of those two keys (`require-sigs`). The mugge key is the
same as in `flake.nix` `nixConfig`, and board-guard checks both lists.
The Pi holds no cache token, because the cache is publicly readable.
Trust: the Pi accepts anything signed by the mugge cache, which means
anything that a holder of a mugge write token (the CI secret, the owner's
Mac) uploads. The installer and the Pi 4 do not use the mugge cache.

Venues without internet: a nix command run on the Pi itself (for example
`nix shell`) waits on substituter timeouts for both caches. A deploy from
the Mac (Section 8.3) copies the paths over and is not affected. Audio is
unaffected (no nix call on the boot or audio path). If you must run nix on
the Pi offline, pass `--option substituters ''` to use only the local store.

### 8.3 Deploy (incremental upgrade)

Run from a clean checkout at the commit you want to deploy, on the Mac:

```sh
NIX_SSHOPTS="-o UserKnownHostsFile=<pinned known_hosts> -o StrictHostKeyChecking=yes -o BatchMode=yes -o ForwardAgent=no" \
  <nixos-rebuild-ng 26.11 store path>/bin/nixos-rebuild boot --no-reexec \
  --flake .#mugge-pi5-deploy --target-host ela@192.168.178.89 --sudo
```

Then **one announced reboot** (Section 8.6) into the new generation.

- Use `boot`, never `switch`. `switch` restarts PipeWire live, which
  interrupts the USBStreamer stream. `boot` only installs the generation
  and points the firmware at it; the change takes effect at the reboot.
- `--no-reexec` is required on the Mac. Without it, the tool re-execs into
  the target's aarch64 binary, which cannot run on darwin.
- The darwin `nixpkgs#nixos-rebuild-ng` 26.11 package names its binary
  `nixos-rebuild`, not `nixos-rebuild-ng`. Call it by its explicit store
  path so that you know which tool runs.
- Use `--sudo`; `--use-remote-sudo` (Sections 3-7) is the old flag name.
- The Mac's own system profile is not touched. Confirm on the Pi that the
  new generation exists: `readlink -f /nix/var/nix/profiles/system`.

After the reboot, check:

- `readlink -f /run/current-system` is the toplevel you built, and
  `nixos-version --configuration-revision` is the commit SHA you deployed.
- `systemctl --failed` and `systemctl --user --failed` are empty.
- Gains: every convolver gain (Mult and Add of all 8 gain nodes, 16
  values) reads exactly 0, checked from `pw-dump` JSON, not from `pw-cli`'s
  six-decimal output. Any other value after a boot is a FAIL; stop and
  report it (`docs/operations/safety.md`).
- PipeWire runs at SCHED_FIFO 88: `ps -L -o tid,cls,rtprio,comm -p $(pgrep -x pipewire)`
  shows `FF 88` for `data-loop.0`.
- **F2 (after a PipeWire restart):** after `systemctl --user restart pipewire`,
  pcm-bridge, level-bridge, signal-gen and Mixxx restart with it (BindsTo/PartOf
  pipewire.service); after a PipeWire crash the bridges and signal-gen come back
  with PipeWire, but Mixxx stays stopped until it is started again (`systemctl
  --user start mixxx`), provided PipeWire itself comes back (after a USB device
  loss it may hit its start limit; then nothing returns until the manual
  recovery). Mixxx starts with no links of its own; GraphManager links it, and
  the gate stays closed until it is opened, so starting Mixxx by hand is not a
  gain increase. In both cases the gate comes back closed with every gain at 0.
  Before any amp goes on, the meters are confirmed live, the gate reads closed,
  and signal-gen reads idle (no tone resumes by itself). If a meter is not live
  within 60 s, restart that bridge by hand. A bridge that loses its PipeWire
  connection while PipeWire keeps running is NOT recovered automatically
  (F-592); the meters then show nothing, and that is not proof of silence.
  (amps-on precondition F2, see safety.md.)

### 8.4 Boot chain and FAT generations

There is no U-Boot and no boot menu. The EEPROM firmware reads
`/boot/firmware/config.txt`, whose `os_prefix=` line selects one generation
directory on the FAT (layout L1s, US-172):

```
/boot/firmware/config.txt        os_prefix=g/<id8>/   (the pointer)
/boot/firmware/g/<id8>/          Image, initrd, cmdline.txt, DTBs, overlays/ (with README), .complete
/boot/firmware/g/MAP.txt         one line per system profile generation: N <id> present|legacy|pruned
```

`<id>` is the 32-character store hash of the system toplevel, and `<id8>`
its first 8 characters. `.complete` holds the full `<id>`. The short name
matters: the firmware skips any file whose path (the `os_prefix=` value
plus the file name) is too long. Under the old `gens/<id>/` layout the
overlay paths were 51 to 67 characters, so no `dtoverlay=` line took
effect. The bootloader hook therefore checks two path classes, with
inclusive limits, before it writes the pointer:

| Class | Files | Limit |
|-------|-------|-------|
| Kernel | `Image`, `initrd`, `cmdline.txt`, the three `bcm2712*` DTBs | 48 characters (`KERNEL_CLASS_MAX`) |
| Overlay | `overlays/README`, `overlays/overlay_map.dtb`, `overlays/hat_map.dtb`, every `dtoverlay=` `.dtbo` | 40 characters (`OVERLAY_CLASS_MAX`; proven by the R5s-c run, architect aa797ef7) |

If a file is missing or over its limit, the hook stops with an error and
`config.txt` stays unchanged. The same happens if two generations share
their first 8 characters: the hook stops with "id8 <x> already holds
toplevel A, new toplevel B", the running system is unaffected, and any
configuration change (which re-hashes the toplevel) fixes it, as does
removing the conflicting `g/<x>/` once it is neither booted nor the
previous generation.

Every deploy writes the new generation completely, marks it `.complete`,
and only then rewrites `config.txt`. A power loss mid-deploy therefore
leaves the previous generation bootable (residual risk: vfat has no atomic
rename, so a power loss during the `config.txt` write itself can leave it
unbootable; recover as in Section 8.5).

Retention (AC2a): the FAT keeps the new, previous, booted and chosen
generation (chosen is the prefix the firmware actually booted from) and
the newest other complete generation, so at least two remain whenever at
least two exist. It also keeps the pinned rollbacks (F-594, from Sprint B,
#97): the `pi5Pinned` list in `nix/nixos/boards/pi5/bootloader.nix`, each
`<id8>` with its reason, today `lxfvf6k4` (1b, Mixxx 2.5 via JACK),
`9v245cbq` and `7b61698i` (the D-110 default boot). The prune step logs
"install-pi5-gen: keeping pinned rollback <id8> (F-594)" for each one it
keeps; a pinned name that
is not on the partition is not recreated. All other generation directories
in `g/` are pruned.
Pruning only happens when the previous `os_prefix=` is known; otherwise
nothing is deleted. A pruned generation is not lost: its store path and
`system-N-link` remain, and a rollback (8.5) writes its directory again.

Old `gens/<id>/` directories (generations built before L1s) stay on the
FAT until two L1s generations are present in `g/` and the previous,
booted and chosen generations are all known, so never on the first L1s
deploy. Even then, the previous, booted and chosen ones are kept. An
image build, `nixos-install` or a chroot removes nothing from `gens/`.
In `g/MAP.txt` such a generation is marked `legacy`.

Stage-only mode: `install-pi5-bootloader --stage-only <toplevel>` runs
every check and writes `g/<id8>/`, prints the `config.txt` it would
write, and then stops. It does not write `config.txt` or `g/MAP.txt` and
prunes nothing (architect 993d02b6).

Under the old `gens/<id>/` layout the firmware merged none of the
`dtoverlay=` lines (path length, see above): no DRM device, and Bluetooth
stayed on. L1s keeps every overlay path within the 40-character limit.
US-172 verifies the result on the Pi 5. A quick secondary cross-check:
`bcm2708_fb.` tokens in `/proc/cmdline` mean the vc4-kms overlay was not
applied. Their absence alone proves nothing (architect ead362c2).

### 8.5 Rollback and recovery

**Rollback over SSH** (the Pi boots and is reachable). On the Pi, with N the
system profile generation to return to (`ls -l /nix/var/nix/profiles/`):

```sh
sudo nix-env --profile /nix/var/nix/profiles/system --switch-generation N
sudo /nix/var/nix/profiles/system/bin/switch-to-configuration boot
grep -n '^os_prefix=' /boot/firmware/config.txt   # must name g/<id8>/ of N (gens/<id>/ if pre-L1s)
```

Then one announced reboot. `switch-to-configuration boot` rewrites the
generation directory if it was pruned and points `os_prefix` at it. Do not
use `nixos-rebuild switch --rollback` or `switch-to-configuration switch`:
both activate live and restart PipeWire. Return to the newer generation the
same way. This procedure was tested in US-163 T54 and T54b on the pre-L1s
layout. Under L1s it is not yet tested on the Pi.

If the 1b or #88 rollback is booted, Mixxx runs with its old flags again
(AE; see safety.md, F-584). It also brings back Mixxx 2.5 via JACK, whose
sound config names "USBStreamer 8ch Output": on that path only F-318
(`jack.self-connect-mode = ignore-external`) keeps Mixxx from linking
straight to the USBStreamer, around the convolver, gains, limiter and
clamp (AD). A rollback is therefore not safety-neutral.

**Known limitation: rollback to a pre-L1s generation.** A generation built
before L1s still writes the old `gens/<id>/` layout when you roll back to
it. It boots, but silently without graphics, and with Bluetooth not
disabled (`disable-bt-pi5` is skipped too). This is the state before
US-172, not a regression. The security specialist rates the Bluetooth part
LOW: the mugge RT kernel is built without Bluetooth, and the system runs no
Bluetooth service (SecSpec acb8fb17 F4,
`secspec-US172-layout-04d8b687-F4-E3devmem-r1.md`).
Gen 6 (`a11skqm2`) was such a pre-L1s rollback target; `g/MAP.txt` lists
it as pruned (read in the D-110 deploy, 2026-11-29).

**Recovery with a card reader** (the Pi does not boot). You need a machine
with an SD card reader. If `config.txt` is missing or truncated (step 3),
you also need the Mac with a checkout of this repository, to regenerate it.

1. Power the Pi off and mount the SD card's FAT partition on another
   machine.
2. Read `g/MAP.txt` and list `g/`. (On a card that has no `g/` yet, use
   `gens/MAP.txt` and `gens/` instead.) Note the directory in the current
   `os_prefix=` line of `config.txt`: that generation is the one that
   fails. Pick the newest other generation (highest number N in `MAP.txt`)
   that is marked `present` and whose `g/<id8>/.complete` holds that
   line's full id. Use a `legacy` generation (its `gens/<id>/.complete`
   holds the id) only as a last resort: it boots without graphics (8.5,
   known limitation).
3. Edit the `os_prefix=` line in `config.txt` to `os_prefix=g/<id8>/` for
   that generation (the first 8 characters of its id). For a `legacy`
   generation, write `os_prefix=gens/<id>/` with the full 32-character id.
   If `config.txt` is missing or truncated, write a new one. On the Mac,
   at the commit of a working generation, run
   `nix eval --raw .#nixosConfigurations.<config>.config.system.build.pi5ConfigTxt`,
   where `<config>` is the configuration that built that generation
   (normally `mugge-pi5-deploy`). `mugge-pi5-bootstrap` gives the same text
   without the `dtoverlay=vc4-kms-v3d-pi5,noaudio` line, and that line only
   affects the display. This prints the exact text the bootloader hook
   writes. Replace `@ID@` in its `os_prefix=` line: with the 8-character id
   if the line reads `os_prefix=g/@ID@/`, or with the full id if it reads
   `os_prefix=gens/@ID@/` (a pre-L1s commit).
4. Put the card back and power on.

The current recovery line for the deployed generations is recorded in the
lab note ("FAT generations").

### 8.6 Safety

- Every reboot, power cycle, tryboot and PipeWire restart interrupts the
  USBStreamer stream. Announce it to the owner first (CLAUDE.md "Warn
  before reboots"). While the owner's standing statement "nothing is
  connected to any Pi output" holds, an announcement is enough; if
  anything has been connected since, wait for the owner.
- All access goes through the change manager's session tiers (OBSERVE,
  CHANGE, DEPLOY). A deploy needs a DEPLOY session with the commit SHA.
- Thermal: the Pi 5 has passive cooling only. During load runs, stop at
  80 °C.

### 8.7 First install (from Raspberry Pi OS)

The stock Raspberry Pi OS kernel on the Pi 5 has no kexec, so the standard
nixos-anywhere bootstrap (Section 2) cannot run. US-163 used install path D
(architect ruling): a RAM-only installer booted once through the Pi
firmware's tryboot, then nixos-anywhere without its kexec phase.

**WARNING:** Step 4 erases the SD card. Everything before it is reversible:
a power cycle brings Raspberry Pi OS back.

The commands below are the ones run in US-163 on 2026-10-24 (Raspberry Pi
OS on `.88`; the installer and NixOS came up on `.89`). Store paths and
SHAs are examples from that run. `<installer known_hosts>` and
`<pinned known_hosts>` are the files described in step 6.

**1. Build the tryboot bundle.** It contains `nixos-installer/` (Image,
initrd, `cmdline.txt`, bcm2712 DTBs, overlays), `tryboot.txt` and
`SHA256SUMS`. The installer is defined in
`nix/nixos/boards/pi5/installer.nix`.

```sh
nix build -L --out-link ./pi5-out \
  .#nixosConfigurations.pi5-installer.config.system.build.pi5TrybootBundle \
  .#nixosConfigurations.mugge-pi5-bootstrap.config.system.build.toplevel
```

In US-163 this ran on the Pi itself, under a temporary single-user Nix on
Raspberry Pi OS, from a git bundle checked out at a declared commit. That
builder no longer exists. Building the bundle on the Mac's aarch64-linux
builder and copying it over has not been tried yet.

**2. Stage the bundle on Raspberry Pi OS's `/boot/firmware`.** On the Pi,
with `F=/boot/firmware` and `B=<bundle path>`:

```sh
cp $F/config.txt ~/config.txt.pre-install          # keep a copy
sudo cp -r --no-preserve=mode,ownership,timestamps $B/nixos-installer $B/tryboot.txt $F/
sync
cd $F && sha256sum -c $B/SHA256SUMS                # every file OK; config.txt unchanged
```

`config.txt` is not modified, so the normal boot is still Raspberry Pi OS.
If the FAT partition is too small for the bundle, the planned fallback was
the same installer on a USB stick. That was never needed, and no commands
for it were written or run.

**3. Tryboot into the RAM installer (announced reboot).** On the Pi:

```sh
sudo systemd-run --on-active=2 /usr/sbin/reboot "0 tryboot"
```

The firmware boots `tryboot.txt` once. The installer runs from RAM and
permits key-only root login (owner-approved, installer only). A plain
reboot or power cycle returns to Raspberry Pi OS; US-163 tested this.

**4. Install with nixos-anywhere. This erases the SD card.** From the Mac,
in a clean checkout:

```sh
nix run --inputs-from . nixpkgs#nixos-anywhere -- \
  --build-on remote \
  --phases disko,install \
  --flake .#mugge-pi5-bootstrap \
  --ssh-option UserKnownHostsFile=<installer known_hosts> \
  --ssh-option StrictHostKeyChecking=yes \
  --ssh-option ForwardAgent=no \
  root@<installer IP>
```

- `--phases disko,install` skips kexec: the installer is already running.
  This is why the command connects as `root@`.
- `--build-on remote`: the installer builds the closure itself, from signed
  caches.
- nixos-anywhere's `reboot` phase is not used; reboot manually (step 5).
- US-163: nixos-anywhere 1.13.0, rc 0, 181 s.

**5. First boot, then switch to the RT configuration.** On the installer,
as root: `systemd-run --no-block systemctl reboot` (announced). The
`mugge-pi5-bootstrap` system boots with the non-RT kernel. Pin its host key
(step 6), then deploy `mugge-pi5-deploy` as in Section 8.3 and do one
announced reboot. After every reboot, compare
`/proc/sys/kernel/random/boot_id` and `uname -r` with the values from
before, to confirm that the Pi really booted again.

**6. Host keys.**

- **Installer hop:** the installer's host key exists only in RAM. In
  US-163 it was recorded trust-on-first-use (`accept-new`) into a fresh,
  throwaway file, `<installer known_hosts>`.
- **Installed system:** at the first NixOS boot, record the host key once
  (`accept-new`) into `<pinned known_hosts>`. From then on, every connection uses that
  file with `StrictHostKeyChecking=yes`, `BatchMode=yes` and
  `ForwardAgent=no` (Section 8.1).
- **Observed in the US-163 install log:** nixos-anywhere passes its own
  `-o UserKnownHostsFile=/dev/null -o StrictHostKeyChecking=no` ahead of
  the `--ssh-option` values. OpenSSH uses the first value it gets, so the
  installer-hop pin was most likely not in effect for nixos-anywhere's own
  connections. This affects only the throwaway installer hop and is on the
  backlog.

### 8.8 Mixxx autostart (US-183)

After a plain boot, greetd starts labwc, and labwc's autostart starts the user unit `mixxx`
(`nix/nixos/dj-autostart.nix`). Mixxx comes up full-screen with no dialog. GraphManager is
already in DJ mode at quantum 256 (D-108) and links Mixxx into the convolver by its dj table.
The gate stays closed and every gain stays at 0 until the owner opens the gate.

- **Which Mixxx.** By default the Pi 5 runs Mixxx main with its native PipeWire backend
  (`mugge.dj.autostart.mixxx.nativePipewire`, D-080), started with
  `--full-screen --locale C --log-level warning`. A Mixxx patch removes the developer
  gate on the PipeWire backend, so `--developer` is no longer needed (F-584, #94). Mixxx
  main is a development build. The fallback is `nativePipewire = false`:
  Mixxx 2.5 under `pw-jack`, linked by the same dj table.
- **Managed settings.** Before every Mixxx start, `mixxx-preseed` replaces `soundconfig.xml`,
  sets the keys listed in `configs/mixxx/mixxx-managed.cfg` (full-screen, library rescan off,
  the Hercules DJControl Mix Ultra mapping) and creates the library database only if it is
  absent. Hand edits to those managed keys are overwritten at the next start; every other
  Mixxx preference is kept. No level, gain, volume, EQ or crossfader key is managed (AE).
- **Menus.** Mixxx runs full-screen with its menu bar hidden (D-094), so Preferences and Quit
  need the keyboard: Alt shows the menu bar.
- **Library database.** Since D-110 (2026-11-29) the default boot runs Mixxx main on a fresh
  library (`~/.mixxx/mixxxdb.sqlite`). The Mixxx 2.5 library was not migrated: it is kept,
  unchanged, as `~/.mixxx/mixxxdb.sqlite.2.5-live-20261129`. Mixxx main writes a newer database
  schema (40); Mixxx 2.5.3 can still open it (backward compatible), but to get the 2.5 library
  back unchanged when you go back to a Mixxx 2.5 generation, stop Mixxx, move `mixxxdb.sqlite`
  and its `-wal`/`-shm`/`-journal` files aside (rename, do not delete), then rename the
  `.2.5-live-20261129` files back to `mixxxdb.sqlite`.
- **Restarts.** Restart Mixxx with `systemctl --user restart mixxx`. After 3 starts within
  120 s the unit stays failed (crash-loop guard); find the cause before you reset it. The
  unit is bound to PipeWire: `systemctl --user restart pipewire` restarts Mixxx too, and if
  PipeWire crashes, Mixxx stays stopped until it is started again. The level and PCM bridges
  and signal-gen are bound to PipeWire in the same way (F-587), so they come back with it.
  A lost PipeWire connection while PipeWire keeps running is not recovered (F-592).
  Each Mixxx restart causes 2 short dropouts (xruns) on the USBStreamer (measured on the
  Pi 5, F-549). With the gate open they can be heard as clicks on all speakers; the venue
  gain and the limiters cap their level. Closing the gate before restarting Mixxx avoids
  them.
- **F-595.** On main `b58e1368` (2026-11-29) Mixxx main hung at start (splash screen,
  the links never finished connecting). Fixed in #94; clean on 5 warm test boots and 5
  Mixxx restarts (QE C2); real power-on starts not yet tested. F-595 stays open until a
  cold-boot series on the default boot has passed.
- Safety (AE): the D-063 gate and the ±1.0 clamp do NOT protect a direct Mixxx -> USBStreamer link; such a link would bypass every gain node. With Mixxx on native PipeWire (D-080), three things prevent it: Mixxx makes no links of its own ([App] pipewire_patchbay_sync = 1, a pinned managed key, drift-tested); its node is set node.autoconnect = false by the 85-mugge-mixxx-never-driver client rule, so the PipeWire client library does not auto-link it; and WirePlumber links nothing (F-551), with the null sink, not the USBStreamer, as the default sink. GraphManager's stray-link removal only mitigates (it removes such a link, with an unmeasured delay). The JACK policy jack.self-connect-mode = ignore-external (F-318) still covers any JACK client, including the Mixxx 2.5 + pw-jack fallback. The gig-blocking item F-545 / US-175 remains open.
- **Before the venue levels are first applied (AE advice, F-541).** Mixxx can import the
  Hercules controller's hardware fader and knob positions when it starts, so the first
  **MUTED · Apply venue levels…** can be louder than expected. The AE advises: master, both channel faders and the headphone
  knob at minimum, the crossfader at centre, and the EQ and gain knobs at 12 o'clock.
