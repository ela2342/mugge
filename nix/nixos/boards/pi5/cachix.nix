# boards/pi5/cachix.nix — the Pi 5 trusts the mugge binary cache (F-535)
#
# Joint Architect + SecSpec ruling (F-535, 2026-11-28; supersedes the
# 2026-10-25 "mugge.cachix stays off the Pi 5"):
# - exactly two substituters, cache.nixos.org first, then mugge.cachix.org;
# - exactly two trusted keys; the mugge key is the same literal as the
#   flake nixConfig in flake.nix (board-guard asserts the equality);
# - require-sigs stays true;
# - no token, netrc or cachix auth on the Pi: the cache is publicly readable;
# - trusted-users is unchanged here (F-456 owns that).
# Trust stated plainly: the Pi accepts any path signed by the mugge cache,
# i.e. anything a mugge write-token holder (CI secret, owner's Mac) uploads.
{ lib, ... }:

{
  nix.settings = {
    substituters = lib.mkForce [
      "https://cache.nixos.org/"
      "https://mugge.cachix.org"
    ];
    trusted-public-keys = lib.mkForce [
      "cache.nixos.org-1:6NCHdD59X431o0gWypbMrAURkbJ16ZPMQFGspcDShjY="
      "mugge.cachix.org-1:5p6UsgwD9LPWgJJaTGrRp5qahNcaq86Ew7Oro9HTevc="
    ];
    require-sigs = true;
  };
}
