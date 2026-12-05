# Zero-Trust 3-Zone Docker Architecture (IPVLAN L2 + 802.1Q Trunking + pfSense)

A consolidated, multi-tier microservices infrastructure running on a single Linux VM inside VMware ESXi while enforcing VM-grade Layer 2 and Layer 3 network isolation. All cross-zone traffic is forced across an 802.1Q VLAN trunk to a dedicated pfSense stateful firewall with implicit-deny policies, post-provisioning air-gapping, and verified Prometheus/Grafana outage alerting.

---

## Overview & Problem Statement

Standard single-host Docker deployments rely on bridge networking and host-local `iptables` NAT. While simple, this model couples application zones to the same host routing table, obscures east-west traffic from external network firewalls, and widens blast radius if an internet-facing reverse proxy is compromised.

This project solves that problem by uniting **hypervisor Layer 2 switching (ESXi vSwitch)**, **Linux 802.1Q VLAN sub-interfaces**, **Docker IPVLAN (L2)**, and a **dedicated pfSense firewall VM**:
- **Zone 1 (`app_zone` / VLAN 10):** NGINX reverse proxy + custom instrumented FastAPI backend.
- **Zone 2 (`db_zone` / VLAN 20):** PostgreSQL 16 with persistent Named Volume storage + sidecar Postgres Exporter.
- **Zone 3 (`mon_zone` / VLAN 30):** Prometheus, Blackbox Exporter (synthetic HTTP probing), and IaC-provisioned Grafana.

Containers in different zones share zero Layer 2 reachability. Even within `app_zone`, a compromised NGINX container cannot open a TCP session to PostgreSQL because pfSense restricts TCP `5432` strictly to FastAPI's static IP.

---

## System Architecture

```mermaid
flowchart TB
    Admin["Admin Workstation<br/>SSH Local Port Forwarding (-L)"]

    subgraph Hypervisor["VMware ESXi Host"]
        subgraph FirewallVM["Dedicated pfSense VM (Zero-Trust L3 Router & Stateful Firewall)"]
            WAN["WAN (vmx0)<br/>SSH:22 & WebGUI:443 Only"]
            OPT2["OPT2 / vmx1.10<br/>GW: 10.0.10.1/24"]
            OPT3["OPT3 / vmx1.20<br/>GW: 10.0.20.1/24<br/>(Empty Ruleset: No Outbound)"]
            OPT4["OPT4 / vmx1.30<br/>GW: 10.0.30.1/24"]
        end

        Trunk["ESXi vSwitch1<br/>802.1Q Trunk (VLAN 4095 / VGT)"]

        subgraph AppHost["Ubuntu App-Server VM (Docker Engine + 8021q Kernel Module)"]
            subgraph Zone1["Zone 1: app_zone (IPVLAN L2 | ens33.10 | 10.0.10.0/24)"]
                NGINX["app-nginx<br/>10.0.10.10:80"]
                FastAPI["app-fastapi<br/>10.0.10.11:8000"]
            end

            subgraph Zone2["Zone 2: db_zone (IPVLAN L2 | ens33.20 | 10.0.20.0/24)"]
                Postgres["db-postgres<br/>10.0.20.10:5432<br/>(pg_data volume)"]
                PGExporter["db-postgres-exporter<br/>10.0.20.11:9187"]
            end

            subgraph Zone3["Zone 3: mon_zone (IPVLAN L2 | ens33.30 | 10.0.30.0/24)"]
                Prometheus["mon-prometheus<br/>10.0.30.10:9090<br/>(alerts.yml)"]
                Blackbox["mon-blackbox<br/>10.0.30.12:9115"]
                Grafana["mon-grafana<br/>10.0.30.11:3000"]
            end
        end
    end

    Admin -->|"Encrypted SSH Tunnel"| WAN
    OPT2 <-->|"VLAN 10 Tagged"| Trunk
    OPT3 <-->|"VLAN 20 Tagged"| Trunk
    OPT4 <-->|"VLAN 30 Tagged"| Trunk

    Trunk <-->|"ens33.10"| Zone1
    Trunk <-->|"ens33.20"| Zone2
    Trunk <-->|"ens33.30"| Zone3

    NGINX -->|"L2 Local HTTP :8000"| FastAPI
    PGExporter -->|"L2 Local SQL :5432"| Postgres
    Grafana -->|"L2 Local PromQL :9090"| Prometheus
    Prometheus -->|"L2 Local Probe :9115"| Blackbox

    FastAPI -.->|"Allowed via OPT2: TCP 5432"| Postgres
    Prometheus -.->|"Allowed via OPT4: TCP 8000"| FastAPI
    Prometheus -.->|"Allowed via OPT4: TCP 9187"| PGExporter
    Blackbox -.->|"Allowed via OPT4: TCP 80"| NGINX
```

### Packet Flow Across the 802.1Q Trunk (`FastAPI → PostgreSQL`)
1. `app-fastapi` (`10.0.10.11`) targets `10.0.20.10:5432`. Because the destination is outside `10.0.10.0/24`, the packet routes to default gateway `10.0.10.1` (pfSense `OPT2`).
2. Using **IPVLAN L2**, the frame shares the Ubuntu host NIC's MAC address and exits `ens33.10`, where Linux's `8021q` module stamps **VLAN ID 10**.
3. ESXi `vSwitch1` (configured with **VLAN 4095 / Virtual Guest Tagging**) forwards the tagged frame unmodified to pfSense `vmx1`.
4. pfSense `vmx1.10` untags VLAN 10, matches `OPT2` rule `PASS TCP 10.0.10.11 → 10.0.20.10:5432`, logs the session in its stateful table, and routes it out `vmx1.20` tagged with **VLAN ID 20**.
5. Ubuntu's `ens33.20` untags VLAN 20 and delivers the segment to `db-postgres`. Return traffic traverses pfSense automatically via the stateful session table—requiring zero outbound rules on `OPT3`.

---

## Key Architectural Decisions & Trade-Offs (ADR)

| Decision Area | Chosen Approach | Alternatives Rejected | Trade-Off & Engineering Rationale |
| :--- | :--- | :--- | :--- |
| **Firewall Placement** | Dedicated **pfSense VM** | Host-local `iptables` / UFW | Adds VM management overhead, but cleanly decouples firewall policy from the container host kernel and models real enterprise hypervisor-to-container segmentation. |
| **Docker Network Driver** | **IPVLAN (L2)** | Docker Bridge, MACVLAN | Bridge bypasses external L3 firewalls. MACVLAN generates unique MACs per container, triggering ESXi security drops unless Forged Transmits/Promiscuous Mode are relaxed. IPVLAN L2 shares the host MAC while assigning routable per-VLAN IPs. |
| **Hypervisor Trunking** | Single ESXi `vSwitch1` (**VLAN 4095 / VGT**) + Linux sub-interfaces | One ESXi vNIC per zone | Multi-vNIC designs hit VM hardware limits and require hypervisor reconfigurations for every new zone. 802.1Q trunking scales cleanly via OS-level `ens33.<vlan>` interfaces. |
| **Firewall Policy & Egress** | Host-to-host single-port rules + **air-gapped** host | Subnet-wide rules (`10.0.10.0/24 → 10.0.20.0/24`), persistent WAN egress | Higher rule maintenance, but prevents a breached NGINX container from touching PostgreSQL (`5432`) and blocks post-provisioning data exfiltration by disabling `LAN` outbound internet access. |
| **Database Telemetry** | Sidecar **Postgres Exporter** in `db_zone` (`TCP 9187`) | Opening `TCP 5432` to `mon_zone` | Adds a ~15 MB container in `db_zone`, but enforces strict least privilege: `mon_zone` scrapes read-only HTTP metrics and never receives SQL port access. |
| **Ingress Heartbeat** | **Blackbox Exporter** from `mon_zone` | NGINX Stub Status inside `app_zone` | Provides fewer worker internals than Stub Status, but validates both NGINX availability and the live cross-VLAN pfSense routing path (`probe_success == 1`). |
| **Alerting & Reloads** | Prometheus `alerts.yml` + `promtool` + **`SIGHUP` hot-reload** | Grafana-managed UI alerts, container restarts | Requires Alertmanager for external paging (unnecessary in an air-gapped lab), but delivers IaC rules, pre-flight syntax linting, and zero-downtime in-memory reloads. |
| **Build & Config Model** | Modular Compose (`include:`), `python:3.12-slim`, `:ro` bind mounts, `.env` (`chmod 600`) | Monolithic YAML, `python:3.12-alpine`, baked config images | `slim` avoids `musl` C-compilation issues with `psycopg2`; `:ro` mounts speed config iteration while blocking container tampering; `.env` centralizes IPs and lab secrets (see Limitations for production upgrade). |

---

## Development Workflow & Human-in-the-Loop Ownership

An LLM was used during development as an implementation accelerator for YAML boilerplate, FastAPI endpoint scaffolding, and shell syntax—mirroring modern 2026 DevOps workflows. All architectural ownership, network engineering, debugging, and verification were driven directly by human engineering decisions:

- **Proactive Topology Scoping:** Beyond the baseline requirement to route Docker zones through a firewall, I deliberately architected pfSense as an independent ESXi VM rather than a host firewall to solve and master real Layer 2 integration across ESXi `vSwitch1` (VLAN 4095 VGT), Linux `8021q` sub-interfaces, and Docker IPVLAN L2.
- **Zero-Downtime Firewall Auditing Under Live Tunnels:** Audited and pruned legacy pfSense rules programmatically from `config.xml` while preserving active SSH and local port-forwarding (`-L`) management tunnels, and caught shell-compatibility failures when pfSense's `tcsh` rejected multi-line PHP commands.
- **Catching Monitoring False-Positive Edge Cases:** During integration testing, Prometheus reported the `nginx-heartbeat` target as `"health":"up"` even before `OPT4` firewall rules existed—because `up` only verified Prometheus reaching the local Blackbox Exporter (`10.0.30.12`). I traced the payload to `probe_success == 0`, verified the missing `OPT4` egress rules, and anchored NGINX alerting on `probe_success` rather than `up`.
- **End-to-End Failure & Isolation Validation:** Verified negative security controls (unauthorized `app_zone` IP timed out on `5432`, `OPT3` empty, `LAN` egress disabled) and executed live database outage drills (`docker stop db-postgres`) to confirm the full alert lifecycle (`inactive` → `pending` → `firing` → auto-`resolved` after scrape/evaluation recovery).

---

## Failure Modes, Security & Limitations

### Observed Failure Modes
- **Database Outage (`db-postgres` stopped):** FastAPI remains online and gracefully returns `"db_status": "blocked_or_unreachable"` on `/db-check`. Within ~45 seconds (15s scrape + `for: 30s` anti-flapping window), `DatabaseZonePostgresDown` transitions to `firing` in Prometheus and Grafana while `app_zone` alerts remain `Normal`. Persistent state survives in `docker-zones_pg_data`, and the alert auto-resolves upon restart.
- **Firewall Misconfiguration / Dropped Route:** Missing `OPT4` rules cause Prometheus scrape timeouts (`context deadline exceeded`) and trigger `up == 0` / `probe_success == 0` alerts without affecting live App-to-DB traffic.
- **Air-Gap Constraint:** Disabling the `LAN` egress rule prevents `apt` updates and new `docker pull` operations until a deliberate maintenance window re-enables it.

### Security Posture & Production Upgrade Path
This architecture enforces strong network segmentation for a single-host lab, with four clear hardening steps required before multi-node production deployment:
1. **Secrets Management:** Migrate `.env` credentials to HashiCorp Vault, Docker Secrets, or Kubernetes External Secrets so secrets never appear in container environment variables (`docker inspect`).
2. **Container Runtime Hardening:** Add non-root `USER` directives, `read_only: true` root filesystems, dropped Linux capabilities (`cap_drop: [ALL]`), and CPU/RAM limits. Note that while IPVLAN isolates namespaces at L2/L3, containers still share the host Linux kernel; strict multi-tenant isolation requires kernel hardening (seccomp/AppArmor) or VM-level sandboxing.
3. **Immutable Artifacts & TLS:** Replace `:ro` host bind mounts with CI/CD-versioned immutable images/ConfigMaps and terminate TLS on NGINX, Grafana, and PostgreSQL (`sslmode=require`).
4. **External Paging & HA:** Deploy **Alertmanager** (routed to PagerDuty/Slack for alert grouping) and configure a CARP HA pfSense pair to eliminate the single-firewall bottleneck.

---

## Quickstart & Verification

### Prerequisites
- VMware ESXi (or equivalent hypervisor) with an internal `vSwitch1` port group configured for **VLAN 4095 (VGT)** connecting `pfSense` (`vmx1`) and `App-Server` (`ens33`).
- pfSense VLAN interfaces configured on `vmx1`: `OPT2` (`VLAN 10`, `10.0.10.1/24`), `OPT3` (`VLAN 20`, `10.0.20.1/24`), `OPT4` (`VLAN 30`, `10.0.30.1/24`).
- Ubuntu host with `8021q` loaded, Linux sub-interfaces `ens33.10`, `ens33.20`, `ens33.30` up, and Docker Engine + Compose v2 installed.

### 1. Create External Docker IPVLAN L2 Networks
```bash
docker network create -d ipvlan --subnet=10.0.10.0/24 --gateway=10.0.10.1 -o parent=ens33.10 -o ipvlan_mode=l2 app_zone
docker network create -d ipvlan --subnet=10.0.20.0/24 --gateway=10.0.20.1 -o parent=ens33.20 -o ipvlan_mode=l2 db_zone
docker network create -d ipvlan --subnet=10.0.30.0/24 --gateway=10.0.30.1 -o parent=ens33.30 -o ipvlan_mode=l2 mon_zone
```

### 2. Configure Environment & Deploy Stack
```bash
git clone <your-repo-url> && cd zero-trust-docker-vlan-lab
cp .env.example .env && chmod 600 .env
# Edit .env to set strong passwords
docker compose up -d --build
```

### 3. Enforce pfSense Zero-Trust Policy
Create only these 4 inter-zone TCP `PASS` rules (leave `OPT3` empty, and disable `LAN` outbound internet access once images are cached):
- **`OPT2`:** `10.0.10.11` → `10.0.20.10:5432` *(FastAPI → PostgreSQL)*
- **`OPT4`:** `10.0.30.10` → `10.0.10.11:8000` *(Prometheus → FastAPI)*
- **`OPT4`:** `10.0.30.10` → `10.0.20.11:9187` *(Prometheus → Postgres Exporter)*
- **`OPT4`:** `10.0.30.12` → `10.0.10.10:80` *(Blackbox → NGINX)*

### 4. Verify Isolation, Telemetry & Alerting
```bash
# 1. Verify all 7 containers are running and db-postgres is healthy
docker compose ps

# 2. Prove least-privilege firewall enforcement (FastAPI succeeds; rogue app_zone IP blocked)
docker run --rm --network app_zone --ip 10.0.10.100 alpine sh -c "\
  wget -qO- [http://10.0.10.10/db-check](http://10.0.10.10/db-check) && echo '' && \
  (nc -zv -w 2 10.0.20.10 5432 || echo 'BLOCKED as expected')"

# 3. Validate Prometheus config, rules, and live heartbeat metrics
docker exec mon-prometheus promtool check config /etc/prometheus/prometheus.yml
docker run --rm --network mon_zone alpine sh -c "\
  wget -qO- '[http://10.0.30.10:9090/api/v1/query?query=probe_success](http://10.0.30.10:9090/api/v1/query?query=probe_success)' && echo '' && \
  wget -qO- '[http://10.0.30.10:9090/api/v1/query?query=pg_up](http://10.0.30.10:9090/api/v1/query?query=pg_up)' && echo ''"

# 4. Simulate DB outage and confirm DatabaseZonePostgresDown fires (~45s) then auto-recovers
docker stop db-postgres && sleep 45
docker run --rm --network mon_zone alpine wget -qO- [http://10.0.30.10:9090/api/v1/alerts](http://10.0.30.10:9090/api/v1/alerts)
docker start db-postgres
```

### 5. Access Services via SSH Local Port Forwarding
```bash
ssh -L 8080:10.0.10.10:80 -L 3000:10.0.30.11:3000 admin@<PFSENSE_WAN_IP>
# App: http://localhost:8080/db-check | Grafana: http://localhost:3000
```
