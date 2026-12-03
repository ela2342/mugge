# audio-pins.nix — F-554: PipeWire and WirePlumber pinned ahead of nixpkgs.
#
# Owner 2026-11-28: "Latest Pipewire is 1.6.12. I think we should bump our
# dependencies here." nixpkgs-unstable (the nixpkgs-pw input) ships 1.6.11,
# so the build recipe (meson flags, nixpkgs patches) comes from there and
# only the source is moved to the 1.6.12 tag. WirePlumber comes from
# nixos-25.11 (0.5.12); only its source moves to 0.5.19, built against our
# PipeWire. Same fetcher as nixpkgs (fetchFromGitLab on the tag), so the
# hashes are comparable with nixpkgs' own (0.5.19 equals nixpkgs-unstable's).
{
  pipewire = {
    version = "1.6.12";
    hash = "sha256-Gi0YsGnvyI0RFDDdDZ06An8os9a8uOQ4BWsqCQCfQGw=";
  };
  wireplumber = {
    version = "0.5.19";
    hash = "sha256-M+cgWxuokT9xy5A6M8r/zbFb8AutOBuWY7CNBqS24vU=";
  };

  # pkg.overrideAttrs (pinSrc fetchFromGitLab "pipewire" pins.pipewire)
  pinSrc = fetchFromGitLab: repo: pin: _: {
    inherit (pin) version;
    src = fetchFromGitLab {
      domain = "gitlab.freedesktop.org";
      owner = "pipewire";
      inherit repo;
      rev = pin.version;
      inherit (pin) hash;
    };
  };
}
