# core-ubuntu26-podman

Reference Core: Ubuntu 26.04 host baseline, rootless Podman, a Caddy edge behind root-owned socket proxies,
and Authelia. Names shared by the lifecycle playbooks live in `ansible/vars.yml`.

## Interface for App packages

App packages rely on these names. Each App writes only its own files here and deletes them on remove.

| Name | Value | Use |
|---|---|---|
| Runtime user | `vpsmith-run`: no sudo, no login shell, lingering enabled | `become_user` for every rootless task; owns every Quadlet |
| Rootless environment | `HOME=/home/vpsmith-run`, `XDG_RUNTIME_DIR=/run/user/<uid>` | `environment:` of rootless tasks (`getent passwd vpsmith-run` gives the uid) |
| Quadlet directory | `/home/vpsmith-run/.config/containers/systemd` | App units, named `<app-id>*` |
| Subordinate IDs | fixed range `runtime_subid_start`:`runtime_subid_count` (165536:65536) of `vpsmith-run` in `/etc/subuid` and `/etc/subgid` | with `UserNS=nomap`, container UID n is host UID range start + n; the fixed range lets safety points return on a rebuilt server |
| Caddy site | `/srv/vpsmith/core-ubuntu26-podman/caddy/sites/<app-id>.caddy` | one site file per App |
| Caddy network attachment | `<quadlet dir>/caddy.container.d/50-<app-id>.conf` containing only `[Container]` `Network=<app-id>-edge.network` | joins Caddy to the App's edge network; daemon-reload, then restart `caddy.service` |
| Caddy reload | `podman exec vpsmith-caddy caddy reload --config /etc/caddy/Caddyfile` (admin socket `/run/caddy-admin.sock`) | validates the whole configuration and activates site changes; a failed reload keeps the running configuration |
| Authentication | `forward_auth authelia:9091` with `uri /api/authz/forward-auth` | protects App routes |
| Login cookie | `authelia_session_<base domain with _>`, for example `authelia_session_example_org` | Apps hide it: `header_up Cookie "(authelia_session[A-Za-z0-9_]*)=[^;]+" "$1=_"` in each `reverse_proxy` |

Apps do not join `vpsmith.network`; it connects only Caddy and Authelia.

## Several servers under one domain

A browser sends the cookie of a domain to every name below it. A server with the base domain `vps1.example.org`
thus also receives the login cookie of a server with the base domain `example.org`. The base domain in the cookie
name lets each Authelia read only its own session. Update the Core on all these servers: while two of them
still use the old name `authelia_session`, the login on the lower domain can fail.

## Operation notes

- `validate` reports a pending reboot (`/run/reboot-required`) as a warning. VPSmith never reboots the
  target: reboot the VPS when convenient, then check the Core again.
- Core configuration changes restart Caddy; App site changes only reload it.
