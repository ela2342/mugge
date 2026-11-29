{ config, lib, pkgs, ... }:
let
  allowlist = config.mugge.firewall.uiAllowlist;
  vnc = config.mugge.vnc.enable;
in
{
  # US-163, owner ruling 2026-10-24: "web ui stays open! vnc is not needed
  # right now." The web UI (8080) is open on the LAN on every system that
  # runs it (known risk F-037). The Pi 5 disables VNC entirely; the Pi 4
  # keeps it open until its own follow-up. The source-address allowlist for
  # 5900 is unused for now (backlog).
  options.mugge.vnc.enable = lib.mkOption {
    type = lib.types.bool;
    default = true;
    description = "Run wayvnc (display.nix) and open TCP 5900 for it.";
  };

  options.mugge.firewall.uiAllowlist = {
    enable = lib.mkEnableOption ''
      source-address allowlist for TCP 5900 (wayvnc). When enabled, 5900
      is removed from allowedTCPPorts and only accepted from the listed
      addresses. An empty list admits no host (fail closed); IPv6 is
      dropped unless listed in v6
    '';
    v4 = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "IPv4 addresses or prefixes allowed to reach 5900.";
    };
    v6 = lib.mkOption {
      type = lib.types.listOf lib.types.str;
      default = [ ];
      description = "IPv6 addresses or prefixes allowed to reach 5900.";
    };
  };

  config = {
    networking = {
      hostName = "mugge";

      # nftables firewall (matches US-000a hardening)
      nftables.enable = true;
      firewall = {
        enable = true;
        allowedTCPPorts = [ 22 ]  # SSH
          ++ lib.optionals (vnc && !allowlist.enable) [ 5900 ]  # wayvnc
          ++ lib.optionals (!config.mugge.bootstrap.minimal) [ 443 8080 ];  # web-ui (443 -> 8080 redirect, F-548)
        allowedUDPPorts = [ 5353 ];           # mDNS
        extraInputRules = lib.mkIf (vnc && allowlist.enable) (lib.concatStringsSep "\n" (
          lib.optional (allowlist.v4 != [ ])
            "ip saddr { ${lib.concatStringsSep ", " allowlist.v4} } tcp dport 5900 accept"
          ++ lib.optional (allowlist.v6 != [ ])
            "ip6 saddr { ${lib.concatStringsSep ", " allowlist.v6} } tcp dport 5900 accept"
        ));
      };
    };

    # F-548 (owner: "I'd prefer port 443"; Architect + SecSpec): the web UI
    # (an unprivileged user unit on 8080, web-ui.nix) is also reachable on
    # 443 by an nftables REDIRECT: inbound only (prerouting; local loopback
    # use of 8080 is unchanged), in an inet table (IPv4 + IPv6). No new
    # privilege, no global ip_unprivileged_port_start change. 8080 stays open
    # too (SecSpec (a)). The firewall's input chain sees the redirected
    # packet with dport 8080, which allowedTCPPorts accepts.
    networking.nftables.tables.mugge-webui-443 = lib.mkIf (!config.mugge.bootstrap.minimal) {
      family = "inet";
      content = ''
        chain prerouting {
          type nat hook prerouting priority dstnat; policy accept;
          tcp dport 443 redirect to :8080
        }
      '';
    };

    # SSH hardening — key-only, no root login
    services.openssh = {
      enable = true;
      settings = {
        PasswordAuthentication = false;
        KbdInteractiveAuthentication = false;
        PermitRootLogin = "no";
      };
    };

    # mDNS via avahi — hostname resolution on local network
    services.avahi = {
      enable = true;
      nssmdns4 = true;
      publish = {
        enable = true;
        addresses = true;
      };
    };
  };
}
