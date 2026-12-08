# Zero-Trust 3-Zone Docker Observability Architecture

A single-host, 3-zone microservices and full-stack observability platform on VMware ESXi enforcing VM-grade Layer 2 and Layer 3 network isolation. Eleven resource-governed Docker containers operate across three dedicated **802.1Q VLANs** mapped to **Docker IPVLAN (L2)** networks, forcing all cross-zone traffic through a dedicated **pfSense stateful firewall** under an implicit-deny, air-gapped policy.

---

## Overview & Problem Statement

Default Docker bridge deployments bind all containers to host-local NAT and `iptables`, leaving east-west traffic invisible to external network firewalls and expanding blast radius when an edge reverse proxy is compromised.

This architecture decouples security enforcement from the container runtime by combining **ESXi `vSwitch1` 802.1Q trunking (VLAN 4095 / VGT)**, **Linux `8021q` sub-interfaces**, **Docker IPVLAN (L2)**, and **pfSense `2.7.2-RELEASE`**:
- **Zone 1 (`app_zone` / VLAN 10):** NGINX reverse proxy (unified entry point for FastAPI and `/grafana/` with WebSocket support) and an instrumented FastAPI backend.
- **Zone 2 (`db_zone` / VLAN 20):** PostgreSQL 16 with persistent Named Volume storage (`pg_data`) and a sidecar Postgres Exporter (`TCP 9187`).
- **Zone 3 (`mon_zone` / VLAN 30):** Three-pillar SRE observability—Prometheus + Blackbox Exporter (RED metrics & heartbeats), cAdvisor + node-exporter (USE infrastructure metrics), Grafana Loki v3 + Grafana Alloy (centralized container logs), and read-only Dashboard-as-Code in Grafana `13.3.2`.

All 11 containers enforce explicit cgroup CPU and memory limits. Outbound internet egress is disabled post-provisioning (`air-gapped`), and administrative access occurs solely through a single SSH local port-forwarding tunnel.

---

## System Architecture

```mermaid
flowchart TB
    Admin["Admin Workstation<br/>Unified SSH Tunnel (-L 2223 / -L 8080)"]

    subgraph Hypervisor["VMware ESXi Host"]
        subgraph FirewallVM["pfSense 2.7.2-RELEASE (L3 Router & Stateful Firewall)"]
            WAN["WAN (vmx0)<br/>TCP 22 & 443 from Admin IP Only"]
            OPT2["OPT2 / vmx1.10<br/>GW: 10.0.10.1/24"]
            OPT3["OPT3 / vmx1.20<br/>GW: 10.0.20.1/24<br/>(Empty Ruleset)"]
            OPT4["OPT4 / vmx1.30<br/>GW: 10.0.30.1/24"]
        end

        Trunk["ESXi vSwitch1<br/>802.1Q Trunk (VLAN 4095 / VGT)"]

        subgraph AppHost["App-Server VM (Ubuntu 26.04.1 LTS | Docker 29.10.1 | Compose v5.8.0)"]
            subgraph Zone1["Zone 1: app_zone (IPVLAN L2 | ens33.10 | 10.0.10.0/24)"]
                NGINX["app-nginx<br/>10.0.10.10:80"]
                FastAPI["app-fastapi<br/>10.0.10.11:8000"]
            end

            subgraph Zone2["Zone 2: db_zone (IPVLAN L2 | ens33.20 | 10.0.20.0/24)"]
                Postgres["db-postgres<br/>10.0.20.10:5432"]
                PGExporter["db-postgres-exporter<br/>10.0.20.11:9187"]
            end

            subgraph Zone3["Zone 3: mon_zone (IPVLAN L2 | ens33.30 | 10.0.30.0/24)"]
                Prometheus["mon-prometheus<br/>10.0.30.10:9090"]
                Grafana["mon-grafana (13.3.2)<br/>10.0.30.11:3000"]
                Blackbox["mon-blackbox<br/>10.0.30.12:9115"]
                cAdvisor["mon-cadvisor<br/>10.0.30.13:8080"]
                NodeExp["mon-node-exporter<br/>10.0.30.14:9100"]
                Loki["mon-loki (v3 TSDB)<br/>10.0.30.15:3100"]
                Alloy["mon-alloy<br/>10.0.30.16:12345"]
            end
        end
    end

    Admin -->|"SSH Tunnel (TCP 22)"| WAN
    OPT2 <-->|"VLAN 10 Tagged"| Trunk
    OPT3 <-->|"VLAN 20 Tagged"| Trunk
    OPT4 <-->|"VLAN 30 Tagged"| Trunk

    Trunk <-->|"ens33.10"| Zone1
    Trunk <-->|"ens33.20"| Zone2
    Trunk <-->|"ens33.30"| Zone3

    NGINX -->|"L2 :8000"| FastAPI
    PGExporter -->|"L2 :5432"| Postgres
    Prometheus -->|"L2 :9115 / :8080 / :9100"| Blackbox
    Prometheus -->|"L2 :8080"| cAdvisor
    Prometheus -->|"L2 :9100"| NodeExp
    Alloy -->|"L2 Push :3100"| Loki
    Grafana -->|"L2 Query :9090 / :3100"| Prometheus
    Grafana -->|"L2 LogQL :3100"| Loki

    FastAPI -.->|"OPT2 PASS: TCP 5432"| Postgres
    NGINX -.->|"OPT2 PASS: TCP 3000 (/grafana/)"| Grafana
    Prometheus -.->|"OPT4 PASS: TCP 8000"| FastAPI
    Prometheus -.->|"OPT4 PASS: TCP 9187"| PGExporter
    Blackbox -.->|"OPT4 PASS: TCP 80"| NGINX
```

---

## Observability & Governance Capabilities

### 1. Three-Pillar SRE Telemetry (RED + USE + Logs)
- **RED Metrics & Heartbeats:** Prometheus scrapes 6 targets every `15s` (`prometheus`, `fastapi`, `postgres`, `nginx-heartbeat`, `cadvisor`, `node-exporter`). Blackbox probes `http://10.0.10.10/nginx-health` across pfSense `OPT4` to validate both NGINX availability and cross-VLAN routing.
- **USE Infrastructure Metrics & Cgroup Limits:** Every container enforces `deploy.resources.limits` (CPU and RAM). `mon-cadvisor` tracks per-container CPU, working-set memory, % of configured cgroup memory limit, and RX/TX throughput; `mon-node-exporter` tracks Ubuntu host CPU, memory, root disk, and load averages.
- **Centralized Log Aggregation:** `mon-alloy` discovers all 11 containers via `/var/run/docker.sock:ro` every `5s`, attaches indexed `container` and `zone` (`app_zone`, `db_zone`, `mon_zone`) labels, and pushes log streams to single-node `mon-loki` v3 (TSDB schema `v13`, filesystem backend).

### 2. Dashboard-as-Code (Zero ClickOps Drift)
Grafana provisions both datasources (`Prometheus` default and `Loki` UID `loki`, `editable: false`) and three read-only JSON dashboards (`disableDeletion: true`, `allowUiUpdates: false`) under folder **`Zero-Trust Infrastructure`**:
- **`Zero-Trust 3-Zone SRE Overview` (`sre-overview.json`):** Zone heartbeats (`probe_success`, `up`, `pg_up`), FastAPI request/error rates and p95 latency, Blackbox probe latency, and PostgreSQL active connections, commits/rollbacks, and Buffer Cache Hit Ratio.
- **`Infrastructure & Container Telemetry` (`infra-resources.json`):** Ubuntu host utilization (CPU, RAM, root disk, load average) alongside per-container CPU, working-set RAM, cgroup memory saturation %, and RX/TX network throughput.
- **`Centralized Zone Logs` (`zone-logs.json`):** Log volume per container (lines/min), isolated App Zone (`{zone="app_zone"}`) and DB Zone (`{zone="db_zone"}`) views, and a unified all-zones stream.

### 3. Verified Alerting Pipeline
`monitoring/prometheus/alerts.yml` evaluates every `15s` with a `for: 30s` anti-flapping window, validated pre-flight via `promtool` and reloaded zero-downtime via `SIGHUP`:
- **`AppZoneNginxDown`:** `probe_success{job="nginx-heartbeat"} == 0`
- **`AppZoneFastAPIDown`:** `up{job="fastapi"} == 0`
- **`DatabaseZonePostgresDown`:** `pg_up == 0 or up{job="postgres"} == 0`

---

## Key Architectural Decisions & Trade-Offs (ADR)

| Decision Area | Chosen Approach | Alternatives Rejected | Trade-Off & Rationale |
| :--- | :--- | :--- | :--- |
| **Network Segmentation** | **Docker IPVLAN (L2)** + **ESXi `vSwitch1` VLAN 4095 (VGT)** + dedicated **pfSense VM** | Docker Bridge, MACVLAN, host `iptables`, multiple ESXi vNICs | Bridge bypasses external L3 firewalls; MACVLAN triggers ESXi MAC-spoofing drops unless hypervisor security is weakened. IPVLAN L2 shares the host MAC while assigning routable VLAN IPs over a single 802.1Q trunk. |
| **Dashboard Management** | **Dashboard-as-Code** (`allowUiUpdates: false`, `disableDeletion: true`, `:ro` mount) | ClickOps UI editing | Prevents ad-hoc dashboard edits in the UI, but guarantees zero configuration drift and full recovery from Git if `grafana_data` is wiped. |
| **Container Telemetry on Docker 29** | **`ghcr.io/google/cadvisor:latest`** | Legacy `gcr.io/cadvisor/cadvisor` | Docker Engine `29.10.1` dropped client API `< 1.44`; legacy `gcr.io` builds fail container discovery on Docker 29, whereas `ghcr.io/google/cadvisor` supports modern daemon APIs. |
| **Log Shipper** | **Grafana Alloy** (`--disable-reporting`) | Promtail | Promtail reached End-of-Life (EOL) on March 2, 2026. Alloy is the actively maintained, OpenTelemetry-native successor compatible with Docker Engine 29's socket API. |
| **Loki Storage & Air-Gap Hygiene** | **Loki v3 TSDB (`schema: v13`)** + analytics/reporting disabled | BoltDB-Shipper, default telemetry enabled | Single-store TSDB lowers memory overhead on single-host labs; disabling reporting on both Loki and Alloy eliminates outbound egress noise in an air-gapped environment. |
| **Observability vs. Isolation** | `cAdvisor` (`privileged: true`, `:ro` mounts), `Alloy` (`docker.sock:ro`), `node-exporter` in `mon_zone` IPVLAN (`pid: host`) | `network_mode: host` for `node-exporter`, opening `TCP 5432` to `mon_zone` | Host mounts are necessary for host/container telemetry, but keeping `node-exporter` inside `mon_zone` IPVLAN keeps port `9100` behind pfSense rather than on `ens33`, and `db-postgres-exporter` prevents `mon_zone` from ever touching SQL port `5432`. |
| **Unified Grafana Entry Point** | **NGINX `/grafana/` reverse proxy** (`OPT2`: `10.0.10.10 → 10.0.30.11:3000`) | Dedicated SSH tunnel to `10.0.30.11:3000` | Trades strict unidirectional `mon_zone → app_zone` flow for a single `:8080` web entry point with WebSocket support. Blast radius stays tightly bounded: FastAPI and other `app_zone` IPs are blocked from `:3000`, and NGINX cannot reach Prometheus (`9090`) or Loki (`3100`). |
| **Alerting & Config Reloads** | Prometheus `alerts.yml` + `promtool` + **`SIGHUP` hot-reload** | Grafana-managed alerts, container restarts | Requires Alertmanager for external paging (not applicable in an air-gapped lab), but keeps alerting decoupled from UI state with pre-flight linting and zero-downtime reloads. |

---

## Development Workflow & Human-in-the-Loop Ownership

LLMs were used as implementation accelerators for Compose boilerplate, dashboard JSON scaffolding, and NGINX/Alloy config syntax. System architecture, networking design, troubleshooting, and security validation were driven directly through hands-on engineering:
- **Hypervisor-to-Container L2 Engineering:** Designed the dedicated pfSense VM + ESXi `vSwitch1` VLAN 4095 trunk + Linux `8021q` + Docker IPVLAN L2 topology to force real L3 firewall inspection on a single VM.
- **Docker 29 Compatibility & EOL Mitigation:** Identified Docker Engine `29.10.1` API compatibility requirements (switching cAdvisor to `ghcr.io/google/cadvisor`) and adopted Grafana Alloy over EOL Promtail.
- **Zero-Trust Validation & Edge-Case Debugging:** Caught Prometheus reporting `nginx-heartbeat` as `up` before `OPT4` rules existed (anchoring alerts on `probe_success` instead of `up`), verified negative firewall controls across `OPT2`/`OPT3`/`OPT4`, audited live pfSense rules without dropping active SSH tunnels, and executed live database outage drills to prove full `inactive → pending → firing → resolved` alert behavior.

---

## Failure Modes, Security & Production Hardening Path

### Verified Failure & Boundary Behavior
- **Database Outage (`docker stop db-postgres`):** FastAPI stays online and returns `"db_status": "blocked_or_unreachable"` on `/db-check`. `DatabaseZonePostgresDown` transitions to `firing` within ~45 seconds while `app_zone` alerts remain `Normal`, and auto-resolves after restart with state intact in `pg_data`.
- **Lateral Movement Containment:** Ephemeral probes from an unauthorized `app_zone` IP (`10.0.10.100`) time out against both PostgreSQL (`10.0.20.10:5432`) and Grafana (`10.0.30.11:3000`). `OPT3` (`db_zone`) has zero outbound rules, and `LAN` internet egress (`ALLOW: APT update`) remains disabled.

### Production Hardening / Future Improvements
Before multi-node production deployment, address these intentional lab trade-offs:
1. **Dedicated Internal Ingress for Observability:** Separate the Grafana reverse proxy onto a dedicated internal management Ingress/VPN rather than sharing the application NGINX proxy.
2. **Secrets Management:** Replace `.env` with HashiCorp Vault, Docker Secrets, or Kubernetes External Secrets so credentials are never exposed in container environment variables.
3. **Runtime & Kernel Hardening:** Enforce non-root `USER` directives, `read_only: true` root filesystems, dropped capabilities (`cap_drop: [ALL]`), and tighter isolation around `cAdvisor`/`Alloy` host mounts (or dedicated monitoring nodes).
4. **TLS, External Paging & HA:** Terminate TLS across NGINX, Grafana, and PostgreSQL (`sslmode=require`), deploy **Alertmanager** for external PagerDuty/Slack routing, replace `:ro` host bind mounts with immutable CI/CD artifacts, and configure a CARP HA pfSense pair.

---

## Quickstart & Verification

### 1. Prerequisites
- ESXi `vSwitch1` port group set to **VLAN 4095 (VGT)** linking pfSense (`vmx1`) and Ubuntu (`ens33`).
- pfSense `2.7.2-RELEASE` VLAN interfaces configured: `OPT2` (`10.0.10.1/24`), `OPT3` (`10.0.20.1/24`), `OPT4` (`10.0.30.1/24`).
- Ubuntu `26.04.1 LTS` with `8021q` sub-interfaces (`ens33.10`, `ens33.20`, `ens33.30`), Docker `29.10.1`, and Compose `v5.8.0`.

### 2. Provision IPVLAN Networks & Deploy Stack
```bash
docker network create -d ipvlan --subnet=10.0.10.0/24 --gateway=10.0.10.1 -o parent=ens33.10 -o ipvlan_mode=l2 app_zone
docker network create -d ipvlan --subnet=10.0.20.0/24 --gateway=10.0.20.1 -o parent=ens33.20 -o ipvlan_mode=l2 db_zone
docker network create -d ipvlan --subnet=10.0.30.0/24 --gateway=10.0.30.1 -o parent=ens33.30 -o ipvlan_mode=l2 mon_zone

cp .env.example .env && chmod 600 .env
# Edit .env with strong passwords, then bring up all 11 containers:
docker compose up -d --build
```
*(After all images finish pulling, disable `ALLOW: APT update` on pfSense `LAN` to enforce the air-gap.)*

### 3. Configure pfSense Inter-Zone Rules (5 Rules Total)
- **`OPT2`:** `TCP 10.0.10.11 → 10.0.20.10:5432` *(FastAPI → PostgreSQL)*
- **`OPT2`:** `TCP 10.0.10.10 → 10.0.30.11:3000` *(NGINX → Grafana UI)*
- **`OPT3`:** *(Leave empty — no outbound traffic from DB zone)*
- **`OPT4`:** `TCP 10.0.30.10 → 10.0.10.11:8000` *(Prometheus → FastAPI)*
- **`OPT4`:** `TCP 10.0.30.10 → 10.0.20.11:9187` *(Prometheus → Postgres Exporter)*
- **`OPT4`:** `TCP 10.0.30.12 → 10.0.10.10:80` *(Blackbox → NGINX)*

### 4. Access & Smoke Tests
```bash
# Unified SSH tunnel from admin workstation (port 3000 tunnel no longer required)
ssh -L 2223:10.0.1.10:22 -L 8080:10.0.10.10:80 admin@<PFSENSE_WAN_IP>
# App:     http://localhost:8080/  and  http://localhost:8080/db-check
# Grafana: http://localhost:8080/grafana/  (Folder: Zero-Trust Infrastructure)
```

Run on `App-Server` to validate all controls:
```bash
# 1. Verify all 11 containers and cgroup resource limits
docker compose ps && docker stats --no-stream

# 2. Verify all 6 Prometheus targets are "up"
docker run --rm --network mon_zone alpine wget -qO- [http://10.0.30.10:9090/api/v1/targets](http://10.0.30.10:9090/api/v1/targets) \
  | grep -oE '"job":"[^"]+"|"health":"[^"]+"'

# 3. Verify Loki readiness and ingestion across all 11 containers & 3 zones
docker run --rm --network mon_zone alpine sh -c "\
  wget -qO- [http://10.0.30.15:3100/ready](http://10.0.30.15:3100/ready) && echo '' && \
  wget -qO- [http://10.0.30.15:3100/loki/api/v1/label/zone/values](http://10.0.30.15:3100/loki/api/v1/label/zone/values) && echo '' && \
  wget -qO- [http://10.0.30.15:3100/loki/api/v1/label/container/values](http://10.0.30.15:3100/loki/api/v1/label/container/values) && echo ''"

# 4. Verify NGINX-proxied Grafana health & Zero-Trust isolation from rogue app_zone IP
docker run --rm --network app_zone --ip 10.0.10.100 alpine sh -c "\
  wget -qO- [http://10.0.10.10/grafana/api/health](http://10.0.10.10/grafana/api/health) && echo '' && \
  (nc -zv -w 2 10.0.20.10 5432 || echo 'DB BLOCKED as expected') && \
  (nc -zv -w 2 10.0.30.11 3000 || echo 'GRAFANA BLOCKED as expected')"
```

For deep-dive packet traces, container cgroup tables, and Day-2 operational runbooks, see [`ARCHITECTURE.md`](./ARCHITECTURE.md).
