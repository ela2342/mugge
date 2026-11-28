{ config, lib, pkgs, ... }:
let
  allowlist = config.mugge.firewall.uiAllowlist;
  vnc = config.mugge.vnc.enable;
in
{
  # US-163, owner ruling 2026-10-24: "web ui stays open! vnc is not needed
  # right now." The web UI is open on the LAN on every system that runs it
  # (known risk F-037), on 443 only since D-098 (owner: "If port 443 works,
  # we no longer need 8080."). The Pi 5 disables VNC entirely; the Pi 4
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
          ++ lib.optionals (!config.mugge.bootstrap.minimal) [ 443 ];  # web-ui (443 -> 8080 redirect, F-548, D-098)
        allowedUDPPorts = [ 5353 ];           # mDNS
        extraInputRules = lib.concatStringsSep "\n" (
          lib.optionals (vnc && allowlist.enable) (
            lib.optional (allowlist.v4 != [ ])
              "ip saddr { ${lib.concatStringsSep ", " allowlist.v4} } tcp dport 5900 accept"
            ++ lib.optional (allowlist.v6 != [ ])
              "ip6 saddr { ${lib.concatStringsSep ", " allowlist.v6} } tcp dport 5900 accept")
          # D-098 (Arch b137dd41, SecSpec 4aac4964 P-2): 8080 is NOT an open
          # port. The input chain admits it only for connections whose
          # original destination was 443, i.e. the redirected ones. A direct
          # LAN connect to :8080 hits the input policy drop; loopback use of
          # 8080 stays allowed through the lo accept.
          ++ lib.optional (!config.mugge.bootstrap.minimal)
            "tcp dport 8080 ct original proto-dst 443 accept"
        );
      };
    };

    # F-548 (owner: "I'd prefer port 443"; Architect + SecSpec): the web UI
    # (an unprivileged user unit on 8080, web-ui.nix) is also reachable on
    # 443 by an nftables REDIRECT: inbound only (prerouting; local loopback
    # use of 8080 is unchanged), in an inet table (IPv4 + IPv6). No new
    # privilege, no global ip_unprivileged_port_start change. The firewall's
    # input chain sees the redirected packet with dport 8080 and accepts it
    # by the ct original proto-dst 443 rule above (D-098); 8080 itself is not
    # in allowedTCPPorts.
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
      # 26.11: publish.{enable,addresses} became avahi-daemon.conf [publish]
      # settings. Same values as before: publishing on, addresses only.
      settings.publish = {
        "disable-publishing" = false;
        "publish-addresses" = true;
      };
    };
  };
}
