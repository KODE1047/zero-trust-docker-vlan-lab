# System Architecture & Day-2 Operations Runbook

## 1. Executive Summary

This document defines the network topology, service inventory, cgroup governance, Zero-Trust firewall policy, three-pillar observability pipeline, and Day-2 operational procedures for the 3-zone Docker IPVLAN lab. All 11 containers run on a single Ubuntu `26.04.1 LTS` host (`App-Server`) inside VMware ESXi, isolated across three 802.1Q VLANs and governed by a dedicated `pfSense 2.7.2-RELEASE` stateful firewall. Post-provisioning internet egress is disabled (`air-gapped`), and all Grafana datasources, dashboards, and Prometheus alert rules are managed declaratively as read-only code.

---

## 2. Host, Hypervisor & Runtime Baseline

| Component | Role | Addressing / Interface | Verified Version & Configuration |
| :--- | :--- | :--- | :--- |
| **ESXi Host** | Type-1 Hypervisor | `<ESXI_HOST_IP>/24` | `vSwitch1` port group set to **VLAN 4095 (VGT 802.1Q Trunk)** |
| **pfSense VM** | L3 Router & Stateful Firewall | WAN `vmx0`: `<PFSENSE_WAN_IP>/24`<br>LAN `vmx1`: `10.0.1.1/24` | `pfSense 2.7.2-RELEASE`; trunk sub-interfaces `vmx1.10` (`OPT2`), `vmx1.20` (`OPT3`), `vmx1.30` (`OPT4`) |
| **`App-Server` VM** | Container Host | `ens33`: `10.0.1.10/24` | Ubuntu `26.04.1 LTS`; `8021q` sub-interfaces `ens33.10`, `ens33.20`, `ens33.30`; Docker `29.10.1`; Compose `v5.8.0` |
| **Grafana Runtime** | Unified UI & Dashboard Engine | `10.0.30.11:3000` (proxied at `/grafana/`) | Grafana `13.3.2` (`GF_SERVER_SERVE_FROM_SUB_PATH=true`) |

---

## 3. Network Topology & Packet Flow Traces

```text
                      [Admin Workstation: <ADMIN_IP>]
                       |  SSH (-L 2223 / -L 8080) & WebGUI (:443)
                       v
        +---------------------------------------------------------+
        |       pfSense 2.7.2-RELEASE (L3 Router / Firewall)      |
        |  WAN vmx0: <PFSENSE_WAN_IP>/24                          |
        |  LAN vmx1: 10.0.1.1/24 (MAC: 00:0c:29:xx:xx:aa)         |
        |   ├── OPT2 (vmx1.10) GW: 10.0.10.1/24  [app_zone]       |
        |   ├── OPT3 (vmx1.20) GW: 10.0.20.1/24  [db_zone]        |
        |   └── OPT4 (vmx1.30) GW: 10.0.30.1/24  [mon_zone]       |
        +---------------------------+-----------------------------+
                                    |
                     ESXi vSwitch1 (VLAN 4095 / VGT Trunk)
                                    |
        +---------------------------+-----------------------------+
        |  App-Server VM (Ubuntu 26.04.1 LTS | Docker 29.10.1)    |
        |  ens33: 10.0.1.10/24 (MAC: 00:0c:29:xx:xx:bb)           |
        |                                                         |
        |  [ens33.10 -> app_zone (IPVLAN L2: 10.0.10.0/24)]       |
        |   ├── app-nginx            (10.0.10.10:80)    ──L2──┐   |
        |   └── app-fastapi          (10.0.10.11:8000)  <─────┘   |
        |                                                         |
        |  [ens33.20 -> db_zone  (IPVLAN L2: 10.0.20.0/24)]       |
        |   ├── db-postgres          (10.0.20.10:5432)  <─L2──┐   |
        |   └── db-postgres-exporter (10.0.20.11:9187)  ──────┘   |
        |                                                         |
        |  [ens33.30 -> mon_zone (IPVLAN L2: 10.0.30.0/24)]       |
        |   ├── mon-prometheus       (10.0.30.10:9090)            |
        |   ├── mon-grafana          (10.0.30.11:3000)            |
        |   ├── mon-blackbox         (10.0.30.12:9115)            |
        |   ├── mon-cadvisor         (10.0.30.13:8080)            |
        |   ├── mon-node-exporter    (10.0.30.14:9100)            |
        |   ├── mon-loki             (10.0.30.15:3100)            |
        |   └── mon-alloy            (10.0.30.16:12345)           |
        +---------------------------------------------------------+
```

### Packet Trace A: `app-fastapi` → `db-postgres` (`OPT2` → `OPT3`)
1. **Routing Decision:** `app-fastapi` (`10.0.10.11`) opens TCP `5432` to `10.0.20.10`. Because the target lies outside `10.0.10.0/24`, the kernel forwards the frame to default gateway `10.0.10.1` (pfSense `vmx1` MAC).
2. **IPVLAN L2 & 802.1Q Tagging:** Sharing the Ubuntu `ens33` MAC (preventing ESXi forged-MAC drops), the frame exits `ens33.10`, where Linux `8021q` inserts a 4-byte **VLAN ID 10** tag.
3. **Hypervisor Switching:** ESXi `vSwitch1` (VLAN `4095`) forwards the tagged frame unmodified to pfSense `vmx1`.
4. **Firewall Inspection & Routing:** `vmx1.10` untags VLAN 10, matches `OPT2` rule `PASS TCP 10.0.10.11 → 10.0.20.10:5432`, records the session in pfSense's state table, and routes it out `vmx1.20` tagged with **VLAN ID 20**.
5. **Delivery & Stateful Return:** Ubuntu `ens33.20` untags VLAN 20 and delivers the segment to `db-postgres`. Return traffic flows back through pfSense via the active state entry—requiring **zero** rules on `OPT3`.

### Packet Trace B: Unified Web Access to Grafana (`Admin → NGINX → Grafana`)
1. The admin browser requests `http://localhost:8080/grafana/`, traversing the encrypted SSH tunnel (`-L 8080:10.0.10.10:80`) through pfSense to `app-nginx` (`10.0.10.10:80`).
2. NGINX matches `location /grafana/` (or `location /grafana/api/live/` for HTTP/1.1 WebSocket upgrades), preserves `Host $http_host` (`localhost:8080`) for subpath redirects and WebSocket `Origin` checks, and proxies to `http://10.0.30.11:3000` without stripping `/grafana/`.
3. The packet exits `ens33.10` (VLAN 10), traverses `vSwitch1`, matches the dedicated `OPT2` rule `PASS TCP 10.0.10.10 → 10.0.30.11:3000`, and is re-tagged as **VLAN 30** out `vmx1.30` to `ens33.30` (`mon-grafana`).
4. Grafana (`GF_SERVER_ROOT_URL=http://localhost:8080/grafana/`, `GF_SERVER_SERVE_FROM_SUB_PATH=true`) serves the UI and queries Prometheus (`10.0.30.10:9090`) and Loki (`10.0.30.15:3100`) strictly at Layer 2 inside `mon_zone`.

---

## 4. Complete Container Inventory & Cgroup Resource Governance (11 Containers)

All 11 containers enforce `restart: unless-stopped` and explicit `deploy.resources.limits` to prevent noisy-neighbor exhaustion on the single Ubuntu VM:

| Zone (VLAN / IF / Subnet) | Container Name | Static IP : Port | Image | CPU / RAM Limits | Persistence, Mounts & Runtime Notes |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`app_zone`** (10 / `OPT2` / `10.0.10.0/24`) | `app-nginx` | `10.0.10.10:80` | `nginx:alpine` | `0.25` / `128M` | `./nginx/default.conf:ro` (`/nginx-health`, `/grafana/`, `/grafana/api/live/`, `/`) |
| **`app_zone`** | `app-fastapi` | `10.0.10.11:8000` | Custom (`python:3.12-slim`) | `0.50` / `256M` | Stateless (`/`, `/health`, `/db-check`, `/metrics`) |
| **`db_zone`** (20 / `OPT3` / `10.0.20.0/24`) | `db-postgres` | `10.0.20.10:5432` | `postgres:16-alpine` | `1.00` / `512M` | Named Volume `pg_data`; `pg_isready` healthcheck |
| **`db_zone`** | `db-postgres-exporter` | `10.0.20.11:9187` | `prometheuscommunity/postgres-exporter:latest` | `0.20` / `64M` | Sidecar; `depends_on: postgres (service_healthy)` |
| **`mon_zone`** (30 / `OPT4` / `10.0.30.0/24`) | `mon-prometheus` | `10.0.30.10:9090` | `prom/prometheus:latest` | `0.50` / `512M` | `prometheus.yml:ro`, `alerts.yml:ro`; volume `prom_data` |
| **`mon_zone`** | `mon-grafana` | `10.0.30.11:3000` | `grafana/grafana:latest` (`13.3.2`) | `0.50` / `512M` | `datasource.yml:ro`, `dashboards.yml:ro`, `dashboards/:ro`; volume `grafana_data`; `depends_on: [prometheus, loki]` |
| **`mon_zone`** | `mon-blackbox` | `10.0.30.12:9115` | `prom/blackbox-exporter:latest` | `0.20` / `64M` | Stateless HTTP `2xx` synthetic prober |
| **`mon_zone`** | `mon-cadvisor` | `10.0.30.13:8080` | `ghcr.io/google/cadvisor:latest` | `0.50` / `256M` | `privileged: true`, `/dev/kmsg`, `:ro` host mounts (`/`, `/var/run`, `/sys`, `/var/lib/docker/`, `/dev/disk/`); `--housekeeping_interval=10s --docker_only=true` |
| **`mon_zone`** | `mon-node-exporter` | `10.0.30.14:9100` | `prom/node-exporter:latest` | `0.20` / `64M` | `pid: host`, `:ro` mounts (`/proc`, `/sys`, `/`); excludes `^/(sys\|proc\|dev\|host\|etc)($\|/)` |
| **`mon_zone`** | `mon-loki` | `10.0.30.15:3100` | `grafana/loki:latest` | `0.50` / `384M` | `loki-config.yml:ro`; volume `loki_data`; TSDB `schema: v13`, `analytics.reporting_enabled: false` |
| **`mon_zone`** | `mon-alloy` | `10.0.30.16:12345` | `grafana/alloy:latest` | `0.25` / `192M` | `config.alloy:ro`, `/var/run/docker.sock:ro`; volume `alloy_data`; `--disable-reporting` |

---

## 5. Zero-Trust Firewall Policy Matrix (`pfSense`)

All interfaces enforce **Implicit Deny**. Only these exact rules exist:

| Interface | Status | Action / Proto | Source | Destination : Port | Purpose |
| :--- | :--- | :--- | :--- | :--- | :--- |
| **`WAN`** | `[ON]` | PASS / TCP | `<ADMIN_IP>` | `WAN IP : 443` | Admin WebGUI access |
| **`WAN`** | `[ON]` | PASS / TCP | `<ADMIN_IP>` | `WAN IP : 22` | Admin SSH & local port-forwarding tunnels |
| **`LAN`** | **`[OFF]`** | PASS / Any | `Any` | `Any` | `ALLOW: APT update` (air-gap enforced; enabled only during maintenance pulls) |
| **`OPT2`** (`app_zone`) | `[ON]` | PASS / TCP | `10.0.10.11` | `10.0.20.10 : 5432` | Allow FastAPI to PostgreSQL |
| **`OPT2`** (`app_zone`) | `[ON]` | PASS / TCP | `10.0.10.10` | `10.0.30.11 : 3000` | Allow NGINX to reverse-proxy Grafana UI (`/grafana/`) |
| **`OPT3`** (`db_zone`) | *(Empty)* | — | — | — | DB zone cannot initiate outbound connections to any zone |
| **`OPT4`** (`mon_zone`) | `[ON]` | PASS / TCP | `10.0.30.10` | `10.0.10.11 : 8000` | Allow Prometheus to scrape FastAPI `/metrics` |
| **`OPT4`** (`mon_zone`) | `[ON]` | PASS / TCP | `10.0.30.10` | `10.0.20.11 : 9187` | Allow Prometheus to scrape Postgres Exporter `/metrics` |
| **`OPT4`** (`mon_zone`) | `[ON]` | PASS / TCP | `10.0.30.12` | `10.0.10.10 : 80` | Allow Blackbox to probe NGINX `/nginx-health` |

*Intra-Zone `mon_zone` Traffic:* `Prometheus → cAdvisor:8080`, `Prometheus → node-exporter:9100`, `Alloy → Loki:3100`, `Grafana → Prometheus:9090`, and `Grafana → Loki:3100` remain strictly at Layer 2 inside `10.0.30.0/24` and require zero pfSense inter-zone rules.

---

## 6. Repository Layout & Configuration Specs

```text
~/docker-zones/
├── compose.yaml                                # Root orchestrator (`include:` across 3 zones)
├── .env                                        # Gitignored (chmod 600); centralized IPs & credentials
├── .env.example                                # Sanitized GitHub template
├── .gitignore
├── ARCHITECTURE.md
├── README.md
├── app/
│   ├── compose.yaml                            # app-nginx & app-fastapi + cgroup limits
│   ├── fastapi/
│   │   ├── Dockerfile                          # python:3.12-slim
│   │   ├── requirements.txt
│   │   └── main.py
│   └── nginx/
│       └── default.conf                        # /nginx-health, /grafana/ (+ /api/live/ WS), / (FastAPI)
├── db/
│   └── compose.yaml                            # db-postgres & db-postgres-exporter + cgroup limits
└── monitoring/
    ├── compose.yaml                            # 7 mon_zone services + 4 named volumes + cgroup limits
    ├── prometheus/
    │   ├── prometheus.yml                      # 15s scrape/eval, 6 jobs
    │   └── alerts.yml                          # 3 rules (group: docker_zones_heartbeats)
    ├── loki/
    │   └── loki-config.yml                     # Loki v3 TSDB (schema v13), filesystem, analytics off
    ├── alloy/
    │   └── config.alloy                        # Docker socket discovery + relabel (container, zone) -> Loki
    └── grafana/
        ├── datasource.yml                      # Prometheus (default) + Loki (uid: loki), editable: false
        ├── dashboards.yml                      # Provider "Docker Zones SRE" -> "Zero-Trust Infrastructure"
        └── dashboards/
            ├── sre-overview.json               # UID: zero-trust-sre-overview (RED + DB + Heartbeats)
            ├── infra-resources.json            # UID: zero-trust-infra-resources (USE Host + Containers)
            └── zone-logs.json                  # UID: zero-trust-zone-logs (Centralized Loki Streams)
```

### Observability Implementation Details
- **Prometheus Jobs (`prometheus.yml`):** `15s` `scrape_interval` and `evaluation_interval` across 6 static jobs: `prometheus` (`localhost:9090`), `fastapi` (`10.0.10.11:8000`), `postgres` (`10.0.20.11:9187`), `nginx-heartbeat` (Blackbox `10.0.30.12:9115` probing `http://10.0.10.10/nginx-health`), `cadvisor` (`10.0.30.13:8080`), and `node-exporter` (`10.0.30.14:9100`).
- **Alert Rules (`alerts.yml`):** Group `docker_zones_heartbeats`, all with `for: 30s` and `severity: critical`:
  - `AppZoneNginxDown`: `probe_success{job="nginx-heartbeat"} == 0`
  - `AppZoneFastAPIDown`: `up{job="fastapi"} == 0`
  - `DatabaseZonePostgresDown`: `pg_up == 0 or up{job="postgres"} == 0`
- **Log Pipeline (`config.alloy` → `loki-config.yml`):** Alloy polls `unix:///var/run/docker.sock` every `5s`, strips leading `/` from `__meta_docker_container_name` into label `container`, maps `__meta_docker_network_name` into label `zone`, and pushes to `http://10.0.30.15:3100/loki/api/v1/push`. Loki stores chunks locally on `loki_data` using TSDB `schema: v13` (`index_` prefix, `24h` period) with `auth_enabled: false`.
- **Dashboard Provisioning (`dashboards.yml`):** Scans `/var/lib/grafana/dashboards` every `30s` with `disableDeletion: true` and `allowUiUpdates: false`:
  - `sre-overview.json`: Zone heartbeats (`probe_success`, `up`, `pg_up`), FastAPI RPS/error rate (`rate(http_requests_total[2m])`), p95 latency (`histogram_quantile(0.95, ...)`), Blackbox `probe_duration_seconds`, and Postgres `pg_stat_database_numbackends`, commits/rollbacks/s, and Buffer Cache Hit Ratio (`blks_hit / (blks_hit + blks_read)`).
  - `infra-resources.json`: Host CPU %, Memory %, Root Disk %, 1m/5m Load Average; per-container CPU cores, working-set RAM, cgroup saturation (`container_memory_working_set_bytes / container_spec_memory_limit_bytes`), and RX/TX bytes/s.
  - `zone-logs.json`: Log lines/min by container (`sum by (container) (count_over_time({container=~".+"}[1m]))`), `{zone="app_zone"}`, `{zone="db_zone"}`, and all-zone stream.
- **NGINX Routing (`app/nginx/default.conf`):** Uses `map $http_upgrade $connection_upgrade`; serves `location = /nginx-health` (`200 "healthy\n"`), redirects `location = /grafana` (`301 $scheme://$http_host/grafana/`), proxies `location /grafana/` and `location /grafana/api/live/` (HTTP/1.1 WebSockets) to `http://10.0.30.11:3000` with `Host $http_host`, and proxies `location /` to `http://10.0.10.11:8000`.

---

## 7. Security & Architectural Trade-Off Notes

- **Host Visibility vs. Runtime Privilege:** `mon-cadvisor` (`privileged: true` + `:ro` host mounts) and `mon-alloy` (`/var/run/docker.sock:ro`) trade minimal container privilege for complete host-wide container cgroup and log visibility. Placing `mon-node-exporter` inside `mon_zone` IPVLAN instead of `network_mode: host` keeps TCP `9100` behind pfSense rather than exposed on `ens33` (while `cAdvisor` provides per-container network throughput).
- **NGINX `/grafana/` Reverse Proxy Boundary:** Allowing `10.0.10.10 → 10.0.30.11:3000` on `OPT2` consolidates web access onto port `8080` while keeping blast radius bounded—neither `app-fastapi` (`10.0.10.11`) nor unauthorized `app_zone` IPs can reach Grafana, and NGINX remains blocked from Prometheus (`9090`), Loki (`3100`), and PostgreSQL (`5432`).
- **Air-Gap Telemetry Hygiene:** Outbound reporting is explicitly disabled on Loki (`analytics.reporting_enabled: false`) and Alloy (`--disable-reporting`) to avoid blocked-egress log noise while `ALLOW: APT update` is off.

---

## 8. Day-2 Operations & Recovery Runbook

### 1. Secure Remote Access (Unified SSH Tunnel)
A separate port `3000` tunnel is no longer required. Open one tunnel from the admin workstation:
```bash
ssh -L 2223:10.0.1.10:22 -L 8080:10.0.10.10:80 admin@<PFSENSE_WAN_IP>
```
- **App-Server SSH:** `ssh -p 2223 <SSH_USER>@localhost`
- **Web App:** `http://localhost:8080/` and `http://localhost:8080/db-check`
- **Grafana UI:** `http://localhost:8080/grafana/` *(Dashboards → `Zero-Trust Infrastructure`)*

### 2. Zero-Downtime Configuration Reloads
- **Prometheus & Alert Rules:**
  ```bash
  docker exec mon-prometheus promtool check config /etc/prometheus/prometheus.yml && \
  docker kill -s HUP mon-prometheus
  ```
- **NGINX Proxy Configuration:**
  ```bash
  docker exec app-nginx nginx -t && docker exec app-nginx nginx -s reload
  ```
- **Grafana Dashboards:** Edit or drop JSON files in `monitoring/grafana/dashboards/` and wait up to `30s` (auto-reloaded by Grafana's provider with no container restart).

### 3. Maintenance Windows (Image Pulls / OS Updates)
1. In pfSense WebGUI (**Firewall → Rules → LAN**), temporarily enable `ALLOW: APT update` and click **Apply Changes**.
2. Execute `apt` updates or `docker compose pull` on `App-Server`.
3. Immediately disable `ALLOW: APT update` and apply changes to restore air-gapped operation.

### 4. Stateful Recovery
All persistent state resides in Docker Named Volumes (`pg_data`, `prom_data`, `grafana_data`, `loki_data`, `alloy_data`). Recreating any container (`docker compose up -d --force-recreate <service>`) preserves data and automatically re-mounts read-only configuration and dashboards.

### 5. Verified Operational Smoke Tests
Run from `~/docker-zones` on `App-Server`:

```bash
# 1. Container health & enforced cgroup limits (11 containers)
docker compose ps && docker stats --no-stream

# 2. All 6 Prometheus targets up
docker run --rm --network mon_zone alpine wget -qO- [http://10.0.30.10:9090/api/v1/targets](http://10.0.30.10:9090/api/v1/targets) \
  | grep -oE '"job":"[^"]+"|"health":"[^"]+"'

# 3. Loki readiness & active labels across all 11 containers / 3 zones
docker run --rm --network mon_zone alpine sh -c "\
  wget -qO- [http://10.0.30.15:3100/ready](http://10.0.30.15:3100/ready) && echo '' && \
  wget -qO- [http://10.0.30.15:3100/loki/api/v1/label/zone/values](http://10.0.30.15:3100/loki/api/v1/label/zone/values) && echo '' && \
  wget -qO- [http://10.0.30.15:3100/loki/api/v1/label/container/values](http://10.0.30.15:3100/loki/api/v1/label/container/values) && echo ''"

# 4. Proxied Grafana health + negative firewall boundary tests from rogue app_zone IP
docker run --rm --network app_zone --ip 10.0.10.100 alpine sh -c "\
  wget -qO- [http://10.0.10.10/grafana/api/health](http://10.0.10.10/grafana/api/health) && echo '' && \
  (nc -zv -w 2 10.0.20.10 5432 || echo 'BLOCKED: 10.0.10.100 -> Postgres:5432') && \
  (nc -zv -w 2 10.0.30.11 3000 || echo 'BLOCKED: 10.0.10.100 -> Grafana:3000')"
```

### 6. pfSense CLI Policy Audit (Option `8` Shell)
```sh
php -r 'require_once("/etc/inc/config.inc"); foreach ($config["filter"]["rule"] ?? [] as $i => $r) { echo "[$i] " . (isset($r["disabled"]) ? "[OFF]" : "[ON]") . " | IF:" . ($r["interface"] ?? "float") . " | " . ($r["type"] ?? "pass") . " | " . ($r["protocol"] ?? "any") . " | " . (isset($r["source"]["any"]) ? "any" : ($r["source"]["network"] ?? $r["source"]["address"] ?? "other")) . " -> " . (isset($r["destination"]["any"]) ? "any" : ($r["destination"]["network"] ?? $r["destination"]["address"] ?? "other")) . ":" . ($r["destination"]["port"] ?? "any") . " | " . ($r["descr"] ?? "") . "\n"; }'
```
