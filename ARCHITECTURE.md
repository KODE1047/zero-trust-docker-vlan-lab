## 1. Executive Summary

This platform runs a segmented, 3-tier microservices stack (**Application**, **Database**, and **Monitoring**) consolidated onto a single Ubuntu host VM (`App-Server`) while enforcing VM-grade Layer 2 and Layer 3 network isolation. Rather than relying on Docker's default internal bridge NAT, each zone operates on a dedicated **802.1Q VLAN** mapped to a **Docker IPVLAN (L2)** network. All inter-zone traffic is forced through an external **pfSense stateful firewall** enforcing a Zero-Trust (implicit deny) policy. Following image provisioning, outbound internet access is disabled (`air-gapped`), and all administrative access occurs exclusively via SSH local port forwarding.

---

## 2. System Topology & Traffic Flow

```text
                       [Admin Workstation: 192.168.167.1]
                         |  SSH Tunnels (TCP 22) / WebGUI (TCP 443)
                         v
              +---------------------------------------------------+
              |        pfSense Firewall (VM on ESXi)              |
              |  WAN vmx0: 192.168.167.130/24                     |
              |  LAN vmx1: 10.0.1.1/24 (MAC: 00:0c:29:90:c7:2f)   |
              |   ├── OPT2 (vmx1.10) GW: 10.0.10.1/24 [App Zone]  |
              |   ├── OPT3 (vmx1.20) GW: 10.0.20.1/24 [DB Zone]   |
              |   └── OPT4 (vmx1.30) GW: 10.0.30.1/24 [Mon Zone]  |
              +------------------------+--------------------------+
                                       |
                        ESXi vSwitch1 (VLAN 4095 / VGT Trunk)
                                       |
              +------------------------+--------------------------+
              |  App-Server VM (Ubuntu 26.04.1 LTS / Docker 29.10)|
              |  ens33: 10.0.1.10/24 (MAC: 00:0c:29:95:8e:32)     |
              |                                                   |
              |  [ens33.10 -> app_zone (IPVLAN L2: 10.0.10.0/24)] |
              |   ├── app-nginx   (10.0.10.10:80)  ──L2──┐        |
              |   └── app-fastapi (10.0.10.11:8000) <────┘        |
              |             │ (TCP 5432 via pfSense OPT2)         |
              |             v                                     |
              |  [ens33.20 -> db_zone  (IPVLAN L2: 10.0.20.0/24)] |
              |   ├── db-postgres          (10.0.20.10:5432)      |
              |   │     └── Named Volume: docker-zones_pg_data    |
              |   └── db-postgres-exporter (10.0.20.11:9187)      |
              |             ^ (TCP 9187 via pfSense OPT4)         |
              |             │                                     |
              |  [ens33.30 -> mon_zone (IPVLAN L2: 10.0.30.0/24)] |
              |   ├── mon-prometheus (10.0.30.10:9090)            |
              |   ├── mon-grafana    (10.0.30.11:3000)            |
              |   └── mon-blackbox   (10.0.30.12:9115)            |
              +---------------------------------------------------+

```

### 802.1Q Trunking & End-to-End Packet Trace (`FastAPI → PostgreSQL`)

Intra-zone traffic (such as `app-nginx` → `app-fastapi`) stays at Layer 2 inside the same IPVLAN broadcast domain. Cross-zone traffic cannot bypass pfSense because containers have no route to sibling VLANs except through their default gateway:

1. **Container Routing (`app-fastapi`):** FastAPI (`10.0.10.11`) initiates a TCP `5432` connection to `10.0.20.10`. Because `10.0.20.10` is outside `10.0.10.0/24`, the kernel forwards the frame to default gateway `10.0.10.1` (resolved via ARP to pfSense `00:0c:29:90:c7:2f`).
2. **IPVLAN L2 & 802.1Q Egress Tagging (`ens33.10`):** The container shares the host MAC (`00:0c:29:95:8e:32`), avoiding ESXi MAC-spoofing drops. As the frame exits `ens33.10`, the Linux `8021q` module inserts a 4-byte **VLAN ID 10** header.
3. **Hypervisor Switching (`ESXi vSwitch1`):** The port group is set to **VLAN 4095 (Virtual Guest Tagging)**, passing the tagged frame transparently to pfSense `vmx1` without stripping tags.
4. **Firewall Inspection (`pfSense OPT2`):** `vmx1.10` strips VLAN Tag 10 and evaluates `OPT2` rules. The packet matches `PASS TCP 10.0.10.11 -> 10.0.20.10:5432`, and pfSense logs the flow in its **state table**.
5. **Inter-VLAN Routing & Re-Tagging (`pfSense OPT3`):** pfSense routes the packet out `vmx1.20`, stamping **VLAN ID 20**, and transmits it back over `vSwitch1` to `App-Server`.
6. **Destination Delivery (`ens33.20` → `db-postgres`):** Ubuntu's `ens33.20` strips VLAN Tag 20 and delivers the segment to `db-postgres` (`10.0.20.10:5432`).
7. **Stateful Return Path:** PostgreSQL replies via `10.0.20.1`. pfSense matches the active state table entry and routes the response back to VLAN 10 without requiring any ingress rule on `OPT3`.

---

## 3. Infrastructure & Service Inventory

### Host & Hypervisor Layer

| Component | Role | Management IP / Gateway | Key Config |
| --- | --- | --- | --- |
| **ESXi Host** | Type-1 Hypervisor | `192.168.167.150/24` (GW `.2`) | `vSwitch1` set to VLAN `4095` (VGT Trunk) |
| **pfSense VM** | L3 Router & Stateful Firewall | WAN `192.168.167.130/24`, LAN `10.0.1.1/24` | `vmx1.10`, `vmx1.20`, `vmx1.30` VLAN interfaces |
| **App-Server VM** | Container Host (Ubuntu 26.04.1 LTS) | `10.0.1.10/24` (`ens33`) | Docker `29.10.1`, Compose `v5.8.0`, `8021q` active |

### Container & Zone Allocation

| Zone (VLAN / pfSense IF) | Subnet / Gateway | Container | Static IP : Port | Image | Persistence / Mounts |
| --- | --- | --- | --- | --- | --- |
| **`app_zone`** (VLAN 10 / `OPT2`) | `10.0.10.0/24` / `.1` | `app-nginx` | `10.0.10.10:80` | `nginx:alpine` | `./nginx/default.conf` (`:ro`) |
| **`app_zone`** (VLAN 10 / `OPT2`) | `10.0.10.0/24` / `.1` | `app-fastapi` | `10.0.10.11:8000` | Custom (`python:3.12-slim`) | Stateless (`/`, `/health`, `/db-check`, `/metrics`) |
| **`db_zone`** (VLAN 20 / `OPT3`) | `10.0.20.0/24` / `.1` | `db-postgres` | `10.0.20.10:5432` | `postgres:16-alpine` | Named Volume `docker-zones_pg_data` |
| **`db_zone`** (VLAN 20 / `OPT3`) | `10.0.20.0/24` / `.1` | `db-postgres-exporter` | `10.0.20.11:9187` | `postgres-exporter:latest` | Sidecar (`depends_on: service_healthy`) |
| **`mon_zone`** (VLAN 30 / `OPT4`) | `10.0.30.0/24` / `.1` | `mon-prometheus` | `10.0.30.10:9090` | `prom/prometheus:latest` | `prometheus.yml` (`:ro`), `alerts.yml` (`:ro`), `prom_data` |
| **`mon_zone`** (VLAN 30 / `OPT4`) | `10.0.30.0/24` / `.1` | `mon-grafana` | `10.0.30.11:3000` | `grafana/grafana:latest` | `datasource.yml` (`:ro`), `grafana_data` |
| **`mon_zone`** (VLAN 30 / `OPT4`) | `10.0.30.0/24` / `.1` | `mon-blackbox` | `10.0.30.12:9115` | `prom/blackbox-exporter:latest` | Stateless HTTP `2xx` synthetic prober |

---

## 4. Zero-Trust Firewall Policy Matrix (`pfSense`)

All interfaces default to **Implicit Deny**. Only the exact flows below are permitted:

| Interface | Status | Protocol | Source | Destination : Port | Purpose |
| --- | --- | --- | --- | --- | --- |
| **`WAN`** | Enabled | TCP | `192.168.167.1` | `WAN IP : 443` | Admin WebGUI access |
| **`WAN`** | Enabled | TCP | `192.168.167.1` | `WAN IP : 22` | Admin SSH & local port-forwarding tunnels |
| **`LAN`** | **Disabled** | Any | `Any` | `Any` | `ALLOW: APT update` (enabled only during maintenance windows) |
| **`OPT2`** | Enabled | TCP | `10.0.10.11` | `10.0.20.10 : 5432` | FastAPI database queries (NGINX at `.10` remains blocked) |
| **`OPT3`** | *(Empty)* | — | — | — | DB zone cannot initiate outbound connections to any zone |
| **`OPT4`** | Enabled | TCP | `10.0.30.10` | `10.0.10.11 : 8000` | Prometheus scrape of FastAPI `/metrics` |
| **`OPT4`** | Enabled | TCP | `10.0.30.10` | `10.0.20.11 : 9187` | Prometheus scrape of Postgres Exporter `/metrics` |
| **`OPT4`** | Enabled | TCP | `10.0.30.12` | `10.0.10.10 : 80` | Blackbox synthetic HTTP probe of NGINX `/nginx-health` |

---

## 5. Repository Structure, Configuration & Alerting

```text
~/docker-zones/
├── compose.yaml                     # Root orchestrator using Compose `include:`
├── .env                             # Centralized IPs & credentials (chmod 600, gitignored)
├── .gitignore                       # Excludes .env and Python cache
├── app/
│   ├── compose.yaml                 # Zone 1 services (app_zone external network)
│   ├── fastapi/
│   │   ├── Dockerfile               # python:3.12-slim with layer-cached pip install
│   │   ├── requirements.txt         # FastAPI, Uvicorn, psycopg2-binary, instrumentator
│   │   └── main.py                  # API endpoints + Prometheus instrumentation
│   └── nginx/
│       └── default.conf             # Reverse proxy to 10.0.10.11:8000 + /nginx-health
├── db/
│   └── compose.yaml                 # Zone 2 services + pg_isready healthcheck + pg_data
└── monitoring/
    ├── compose.yaml                 # Zone 3 services + prom_data & grafana_data
    ├── prometheus/
    │   ├── prometheus.yml           # 15s scrape & evaluation intervals, 4 jobs
    │   └── alerts.yml               # 3 alert rules (group: docker_zones_heartbeats)
    └── grafana/
        └── datasource.yml           # Auto-provisioned Prometheus datasource (IaC)

```

### Alerting Policy (`alerts.yml`)

All rules evaluate every **15 seconds** with a **`for: 30s`** pending window to suppress transient restart noise:

| Alert Name | Zone | PromQL Expression | Failure Mode Caught |
| --- | --- | --- | --- |
| **`AppZoneNginxDown`** | `app_zone` | `probe_success{job="nginx-heartbeat"} == 0` | NGINX outage, HTTP 5xx, or `OPT4` routing failure |
| **`AppZoneFastAPIDown`** | `app_zone` | `up{job="fastapi"} == 0` | FastAPI process crash or port `8000` unreachable |
| **`DatabaseZonePostgresDown`** | `db_zone` | `pg_up == 0 or up{job="postgres"} == 0` | PostgreSQL engine crash OR exporter/firewall failure |

---

## 6. Day-2 Operations & Recovery Runbook

### Secure Access (From Admin Workstation)

No application or monitoring ports are exposed on pfSense WAN. Use SSH local port forwarding:

* **Administer `App-Server`:** `ssh -L 2223:10.0.1.10:22 admin@192.168.167.130` (then `ssh -p 2223 devops@localhost`)
* **Access Web App & Grafana:** `ssh -L 8080:10.0.10.10:80 -L 3000:10.0.30.11:3000 admin@192.168.167.130`
* App endpoints: `http://localhost:8080/` and `http://localhost:8080/db-check`
* Grafana UI: `http://localhost:3000` (credentials in `~/docker-zones/.env`)



### Standard Maintenance Procedures

* **Full Stack Start/Stop:** Run `docker compose up -d` or `docker compose stop` from `~/docker-zones`. All containers use `restart: unless-stopped` and recover automatically on host reboot.
* **Safe Prometheus Rule Updates (Zero Downtime):**
1. Edit `monitoring/prometheus/alerts.yml` or `prometheus.yml`.
2. Validate syntax pre-flight: `docker exec mon-prometheus promtool check config /etc/prometheus/prometheus.yml`
3. Hot-reload without dropping scrapes: `docker kill -s HUP mon-prometheus`


* **Adding New Images or OS Updates:** Temporarily enable `ALLOW: APT update` on pfSense `LAN`, pull updates/images on `App-Server`, then immediately disable the rule to restore the air-gap.
* **Database Recovery:** Because PostgreSQL writes to the Docker Named Volume `docker-zones_pg_data`, destroying and recreating `db-postgres` (`docker compose up -d --force-recreate postgres`) preserves all database state.

---

# Part 2: Presentation Pitch, Trade-Off Defense & Senior Q&A

## Step 1: Your 2-Minute Executive Opening (What to Say)

> *"I built a consolidated 3-zone microservices architecture—Application, Database, and Monitoring—on a single Ubuntu VM inside ESXi, while preserving strict VM-level network isolation. Instead of using Docker's default bridge networking where inter-container security lives only in host iptables, I used 802.1Q VLAN trunking and Docker IPVLAN L2 so every cross-zone packet is forced up to an external pfSense Zero-Trust firewall. The environment is air-gapped after provisioning, monitored via synthetic and sidecar exporters, and verified end-to-end with Prometheus alerting integrated into Grafana. I documented the full system as a handoff runbook so any engineer can operate or troubleshoot it without me."*

---

## Step 3: Engineering Trade-Off Defense (Grouped by 4 Pillars)

Use this structure when explaining **why** you made each choice: *Options Considered → Trade-Off → Decision.*

### Pillar 1: Networking & Isolation

* **Docker IPVLAN (L2) vs. MACVLAN vs. Bridge:**
* *Bridge* relies on Docker NAT and host-local iptables—easy, but bypasses external firewalls like pfSense.
* *MACVLAN* assigns a unique MAC address to every container, which triggers ESXi's default security policy (rejecting forged MACs/promiscuous mode).
* *IPVLAN (L2)* gives every container a routable IP on its VLAN while sharing the host's `ens33` MAC address—giving us native pfSense firewall enforcement with zero ESXi security weakening.


* **802.1Q VLAN Trunking (VLAN `4095`) vs. Multiple ESXi vNICs:**
* Adding separate vNICs per zone doesn't scale (ESXi limits vNICs per VM and requires VM hardware edits for every new zone). A single 802.1Q trunk carries unlimited logical zones over one virtual wire via Linux sub-interfaces (`ens33.10/.20/.30`).


* **Least-Privilege Host/Port Rules vs. Subnet-Wide Rules:**
* Allowing `10.0.10.0/24 → 10.0.20.0/24` would let a compromised NGINX reverse proxy connect straight to PostgreSQL. Restricting `OPT2` exclusively to `10.0.10.11 → 10.0.20.10:5432` contains the blast radius if the front-end is breached.


* **Air-Gap After Provisioning (`ALLOW: APT update` Disabled):**
* Leaving outbound `any -> any` open lets a compromised container exfiltrate data or download malware. Disabling the `LAN` rule once images are cached enforces zero egress while keeping SSH management intact.



### Pillar 2: Container & Build Architecture

* **Modular Compose (`include:`) + `.env` (`chmod 600`) vs. Hardcoded YAML vs. Docker Secrets:**
* Hardcoding IPs and passwords leaks credentials in Git and causes drift across files. Docker Secrets are ideal for sensitive runtime values, but cannot interpolate static Compose network IPs. A centralized, owner-only `.env` file paired with `.gitignore` acts as a single source of truth for both IPs and credentials in a single-host lab.


* **`python:3.12-slim` vs. `python:3.12-alpine` vs. Full `python:3.12`:**
* Full Debian (~1 GB) bloats image size and attack surface. Alpine (~50 MB) uses `musl` libc, forcing slow C-source compilation for Python database drivers (`psycopg2`). `slim` (~130 MB) supports pre-compiled `manylinux` wheels for fast, minimal builds.


* **Read-Only Bind Mounts (`:ro`) vs. Baked Config Images:**
* Baking `nginx.conf` or `alerts.yml` requires an image rebuild for every tweak. Mounting configs `:ro` enables instant iteration and hot-reloads while blocking a compromised container from modifying its own config.


* **`condition: service_healthy` vs. Basic `depends_on`:**
* Basic `depends_on` only checks whether the container process started, causing `db-postgres-exporter` to fail while Postgres is still initializing. Pairing `pg_isready` with `service_healthy` guarantees deterministic startup ordering.



### Pillar 3: Observability & Security Boundary

* **Sidecar Postgres Exporter in `db_zone` (`9187`) vs. Exposing SQL (`5432`) to `mon_zone`:**
* Prometheus only scrapes HTTP anyway, and running the exporter inside `db_zone` ensures `mon_zone` never receives firewall permission to touch PostgreSQL's SQL port `5432`.


* **Blackbox Exporter (`mon_zone`) vs. Internal NGINX Stub Status:**
* Stub Status only checks NGINX's local process inside `app_zone`. Blackbox probes `[http://10.0.10.10/nginx-health](http://10.0.10.10/nginx-health)` across pfSense—validating both NGINX availability and the live network/firewall path simultaneously.


* **Provisioned Grafana Datasource (`datasource.yml`) vs. Manual WebUI Setup:**
* Manual UI clicks disappear if a container/volume is rebuilt. Provisioning via YAML applies Infrastructure-as-Code principles so monitoring is reproducible from code.



### Pillar 4: Alerting & Operational Lifecycle

* **Prometheus Alert Rules (`alerts.yml`) vs. Grafana-Managed Alerts:**
* Prometheus rules are clean YAML (IaC), lintable with `promtool`, and continue evaluating even if Grafana goes down. Alertmanager was intentionally omitted because the lab is air-gapped with no external SMTP/Slack endpoint; Grafana's Alerting UI surfaces live Prometheus states directly.


* **`SIGHUP` Hot-Reload vs. Container Restart:**
* Restarting Prometheus drops scrapes and risks a crash loop if a YAML typo exists. Running `promtool` + `SIGHUP` validates first and reloads in memory with zero monitoring downtime.


* **`docker stop` (`SIGTERM`) vs. `docker kill` (`SIGKILL`) for Outage Testing:**
* `SIGTERM` flushes PostgreSQL cleanly to `pg_data`, safely proving `pg_up == 0` alert firing without risking database corruption or altering production firewall rules.



---

## Step 6: Production Readiness Gaps & Anticipated Senior Q&A

Proactively mention these four upgrades before your senior asks:

1. **Secrets Management:** Replace `.env` with **HashiCorp Vault**, **Docker Secrets**, or **Kubernetes External Secrets** so database passwords never exist in plaintext or `docker inspect` environment variables.
2. **Immutable CI/CD Artifacts:** Replace host bind mounts (`default.conf`, `alerts.yml`) with versioned CI/CD-built images or ConfigMaps so multi-node deployments cannot suffer host config drift.
3. **Container Hardening:** Enforce non-root `USER` directives, `read_only: true` container filesystems, dropped Linux capabilities (`cap_drop: [ALL]`), and explicit CPU/RAM limits (`deploy.resources.limits`) to prevent noisy-neighbor exhaustion.
4. **External Notification Routing & TLS:** Add **Alertmanager** (for deduplication/grouping to PagerDuty or Slack), put TLS certificates in front of NGINX/Grafana/Postgres (`sslmode=require`), and run a high-availability pfSense pair (CARP).

### Tough Senior Questions & Crisp Answers

* **Q: *"If a container in `app_zone` gets rooted, can the attacker jump straight to `db_zone` since both containers share the same Ubuntu Linux kernel?"***
* **A:** *"They cannot jump over the network because IPVLAN isolates their namespaces onto separate VLANs (`10` vs. `20`) and `OPT2` blocks everything except FastAPI→Postgres `5432`. However, because containers share the host kernel, a kernel-level container escape would bypass network isolation—which is why in production I would pair network segmentation with non-root users, seccomp/AppArmor profiles, or separate VMs/gVisor for strict multi-tenant workloads."*


* **Q: *"Why did you see `nginx-heartbeat` report `up` when `OPT4` had no firewall rules yet?"***
* **A:** *"Because Prometheus's `up` metric only measures whether Prometheus could scrape the Blackbox Exporter container itself (`10.0.30.12`, same zone). The actual NGINX reachability is measured inside Blackbox's payload via `probe_success`, which stayed `0` until `OPT4` allowed port `80`. That's why my NGINX alert evaluates `probe_success == 0`, not `up == 0`."*


* **Q: *"Why didn't you add a firewall rule on `OPT3` (`db_zone`) so PostgreSQL can send query results back to FastAPI?"***
* **A:** *"pfSense is a stateful firewall. Once `OPT2` permits FastAPI's initial TCP SYN to `10.0.20.10:5432`, pfSense tracks the flow in its state table and permits return packets automatically. Keeping `OPT3` empty prevents a compromised database from initiating reverse shells or lateral movement outward."*



---

# Part 3: Day-2 Capabilities, Key Terms & Live Demo Script

## Step 4: Operational Capabilities Matrix (Abilities Over Memorized Flags)

Frame this section around *what you know each tool is capable of doing* when debugging or operating the system:

| Tool | Core Operational Capabilities (What You Can Achieve) |
| --- | --- |
| **Docker Engine & Compose** | **• Deep Metadata Inspection:** Extract exact container IPs, MACs, mounted volumes, restart policies, and health states programmatically.<br>

<br>**• Modular Lifecycle Control:** Orchestrate multi-zone stacks from one root file while targeting single services (`up -d prometheus`) without touching sibling zones.<br>

<br>**• Zero-Downtime Signal Delivery:** Send OS signals (`SIGHUP`) into a running container process to hot-reload configs without restarting it.<br>

<br>**• Ephemeral Diagnostic Containers:** Launch disposable containers directly inside any isolated IPVLAN zone (`app_zone`, `mon_zone`) to test firewall boundaries and HTTP endpoints without bloating production images with debug tools like `curl` or `nc`.<br>

<br>**• Safe Persistence Management:** Verify and retain stateful data in Named Volumes independently of container lifecycles. |
| **pfSense & SSH** | **• Programmatic Policy Auditing:** Query `config.xml` directly from the firewall shell to audit exact enabled/disabled rules without noise from auto-generated system rules.<br>

<br>**• Stateful Flow Enforcement:** Enforce unidirectional zero-trust policies and instantly isolate or air-gap hosts by toggling a single egress rule.<br>

<br>**• Zero-Exposure Tunneling:** Reach internal-only management ports (Ubuntu SSH, NGINX, Grafana) securely through encrypted SSH local port forwarding without opening WAN ports. |
| **Prometheus & `promtool**` | **• Pre-Flight Validation:** Lint YAML and PromQL syntax *before* loading changes so bad edits never crash live monitoring.<br>

<br>**• Programmatic Health & Alert Queries:** Query live HTTP APIs (`/api/v1/targets`, `/api/v1/rules`, `/api/v1/alerts`, `/api/v1/query`) to verify scrape errors, active alerts, and exact metric values from the CLI.<br>

<br>**• Anti-Flapping Evaluation:** Separate momentary blips (`pending`) from real incidents (`firing`) using `for:` timers. |
| **Blackbox & Postgres Exporters** | **• Cross-Zone Synthetic Probing:** Measure real user-path availability and latency across firewalls.<br>

<br>**• Least-Privilege Metric Translation:** Translate internal database health (`pg_up`) into read-only HTTP metrics without exposing SQL ports. |
| **Grafana** | **• Reproducible IaC Provisioning:** Auto-wire datasources on startup from version-controlled YAML.<br>

<br>**• Unified Visibility:** Correlate time-series heartbeats (`up`, `pg_up`, `probe_success`) with live Prometheus alert state transitions (`Normal` → `Pending` → `Firing`). |
