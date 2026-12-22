# Homelab (`f-hserver`)

Docker Compose stacks, custom services, and host configuration for `f-hserver` (Ubuntu Linux, x86_64).

> All secrets, API keys, and runtime data are excluded or replaced with `CHANGE_ME_*` placeholders. See [`.gitignore`](.gitignore) and each service's `.env.example` where applicable.

## Services Overview

| Stack | Directory | Services | Ports (host) | Notes |
| --- | --- | --- | --- | --- |
| **Nextcloud** | [`nextcloud/`](nextcloud/) | Nextcloud 33 (custom Apache + `ffmpeg`), MariaDB 10.11, Redis, Cron, Collabora Online, Caddy (`internal-tls`) | `127.0.0.1:8090`, `127.0.0.1:9980` | Exposed over Tailscale HTTPS via Tailscale Serve (`f-hserver.tail9a8a7f.ts.net`); includes `.well-known` CalDAV/CardDAV redirects and HSTS |
| **Homelab Dashboard** | [`homelab-dashboard/`](homelab-dashboard/) | Nginx (unprivileged), `auth-service`, `files-api`, `stats-api`, `docker-socket-proxy` | `9999` | Single-origin dashboard with isolated internal networks, read-only `/home/frost/store` mount, hardened containers (`cap_drop: ALL`, `read_only: true`, `no-new-privileges`), and one-time `/setup` token auth |
| **Jellyfin** | [`jellyfin/`](jellyfin/) | Jellyfin | `8290`, `7359/udp` | Hardware transcoding via `/dev/dri` (`render`/`video` groups), media mounted from `/home/frost/store/Jellyfin` |
| **Servarr Stack** | [`servarr/`](servarr/) | Sonarr, Radarr, Prowlarr, Lidarr, Bazarr, qBittorrent, FlareSolverr, Recyclarr v8 | `8989`, `7878`, `9696`, `8686`, `6767`, `8080`, `6881` (TCP/UDP), `8191` | Automated media management with TRaSH Guides anime Remux-1080p Recyclarr configs (`TZ=Asia/Kolkata`) |
| **Odysseus** (external repo) | `~/odysseus` | `odysseus`, `ntfy`, `searxng`, `chromadb` | `100.98.175.91:7000`, `127.0.0.1:8091`, `127.0.0.1:8081`, `127.0.0.1:8100` | Running from cloned upstream repo (`odysseus-dev/odysseus`); not vendored here |
| **Watchtower** | [`watchtower/`](watchtower/) | `nickfedor/watchtower` | — | Daily automatic container updates (`WATCHTOWER_CLEANUP=true`, `WATCHTOWER_POLL_INTERVAL=86400`) |
| **SearXNG** (inactive) | [`searxng/`](searxng/) | SearXNG, Valkey 8 (`searxng-redis`) | `9700` | Config retained on disk; not currently running (Odysseus runs its own SearXNG on `127.0.0.1:8081`) |
| **Samba** | [`samba/`](samba/) | `smbd` / `nmbd` | `139`, `445` | Host `/etc/samba/smb.conf` exposing `[store]` (`/home/frost/store`, authenticated) |
| **Wake-on-LAN** | [`systemd/`](systemd/) | `wol.service` | — | Enables WoL (`ethtool -s enp1s0 wol g`) on boot |

## Tailscale Serve Routing

Recorded in [`tailscale/serve-status.txt`](tailscale/serve-status.txt):

```text
https://f-hserver.tail9a8a7f.ts.net (tailnet only)
|-- /        proxy http://127.0.0.1:8090
|-- /cool    proxy http://127.0.0.1:9980/cool
|-- /browser proxy http://127.0.0.1:9980/browser
|-- /hosting proxy http://127.0.0.1:9980/hosting
```

## Other Host Services (Not Vendored)

- **Odysseus** (`~/odysseus`) — cloned from `https://github.com/odysseus-dev/odysseus.git`
- **LibreChat** (`~/LibreChat`) — local runtime data directories only (`data-node`, `logs`, `meili_data_*`)
- **DuckDNS** — updated every 5 minutes via user crontab (`~/duckdns/duck.sh`)

## Deploying a Stack

```bash
cd <service-dir>
# If present:
cp .env.example .env && $EDITOR .env
docker compose up -d
```

For **Nextcloud**, note that `internal-tls` expects Tailscale certificates at `/var/lib/tailscale/certs/`.
For **Recyclarr**, fill in your real Radarr and Sonarr API keys in `servarr/recyclarr/configs/*.yml` before starting.
For **SearXNG**, set a random `secret_key` in `searxng/config/settings.yml`.
