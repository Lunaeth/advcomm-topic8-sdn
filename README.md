# MITS 5200G — Group 5 · Topic 8: Application-Aware Routing with SDN

**English** | [简体中文](README.zh-CN.md)

> **Course:** MITS 5200G Advanced Communication Networks (Fall 2026)  
> **Repository:** `https://github.com/Lunaeth/advcomm-topic8-sdn`  
> **Status:** Stage 4 Complete — Integrated & Verified (`31/31` unit tests PASS; `27/27` Ubuntu VM B0/B1/B2 runs PASS)

## 1. Project Overview

This project implements an application-aware Software-Defined Networking (SDN) system in **Mininet** using **Open vSwitch (OpenFlow 1.3)** and a custom Python **OS-Ken** controller. Instead of sending all flows over one shortest path (`B0`), the controller classifies three concurrent applications by transport protocol and port number and routes each flow across a distinct path that satisfies its bandwidth, delay, and packet-loss targets (`B1`/`B2`). A fourth branch (`P4`) serves as an eligible backup path when network conditions change (`B2`), protected by 2-check violation confirmation, a 5 s elective hold-down, and non-revertive path selection to prevent route flapping.

### Network & Traffic Summary

- **Topology (`config/scenarios.json` — frozen):** 1 external controller (`c0`), 6 OVS switches (`s1–s6`, DPIDs `1–6`), 6 hosts (`h1–h6`), and 14 bidirectional data links (6 access links + 8 inter-switch core links).
- **Four Core Branches:**
  - `P1` (`s1 - s2 - s6`): 20 Mbps, 2 ms/link, 0.5% loss on `s1–s2` (~9 ms base RTT) — initial Interactive path
  - `P2` (`s1 - s3 - s6`): 60 Mbps, 12 ms/link, 0% loss (~49 ms base RTT) — initial Bulk TCP path
  - `P3` (`s1 - s4 - s6`): 15 Mbps, 3 ms/link, 0% loss (~13 ms base RTT) — initial Sensor UDP path
  - `P4` (`s1 - s5 - s6`): 40 Mbps, 5 ms/link, 0% loss (~21 ms base RTT) — eligible backup path
- **Three Concurrent Application Classes (`config/policies.json` — VM-calibrated final freeze):**

| Application Class | Endpoints | Protocol & Port | Final Service Objective (`config/policies.json`) |
|---|---|---|---|
| **Interactive messages** | `h1 (10.0.0.1) <-> h4 (10.0.0.4)` | UDP `5001` | `p95 RTT <= 38 ms`*, loss `<= 2.0%`*, goodput `>= 0.9 Mbps` |
| **Bulk data transfer** | `h2 (10.0.0.2) -> h5 (10.0.0.5)` | TCP `5002` (`iperf3`) | Receiver goodput `>= 20 Mbps`, `p95 RTT <= 120 ms`*, probe loss `<= 1.0%` |
| **Sensor data** | `h3 (10.0.0.3) -> h6 (10.0.0.6)` | UDP `5003` | Forward loss `<= 0.2%`, `p95 RTT <= 60 ms`, goodput `>= 0.18 Mbps` |
| **Branch probes** | `h1 <-> h4` (pinned to `P1–P4`) | UDP `6001–6004` | Continuous 2 s RTT & 5 s forward-loss monitoring |

*\*Calibration note: Nominal design targets (`interactive`: `30 ms` / `1.0%`; `bulk`: `100 ms`) were calibrated on the Ubuntu 24.04 VirtualBox VM (`f0f6428`) to absorb 6–10 ms VM scheduling tail jitter on `P4` (measured ~27–31 ms) and short 5 s window binomial variance from `P1`'s 0.5% baseline loss, while still catching degraded `P1` (~50 ms) and 5% loss events cleanly.*

### Verified Stage 4 Summary (`results/m4-final/`)

Full 27-run verification (`3` repetitions each for `steady B0/B1/B2`, `delay B0/B1/B2`, `bandwidth B2`, `loss B2`, and `infeasible B2`; `0` failures in [checks.json](results/m4-final/checks.json); full methodology in [results/m4-final/README.md](results/m4-final/README.md)):

| Scenario / Window | Mode | Interactive p95 RTT (ms) | Bulk Goodput (Mbps) | Sensor Loss (%) | Key Outcome |
|---|---|---:|---:|---:|---|
| **Steady (`10–70 s`)** | `B0` | `27.32 ± 2.38` | `16.14 ± 0.38` | `0.54 ± 0.02` | `P1` congestion breaks Bulk & Sensor targets |
| **Steady (`10–70 s`)** | `B1` | `13.52 ± 0.19` | `24.99 ± 0.00` | `0.00 ± 0.00` | All 3 classes meet targets on `P1/P2/P3` |
| **Steady (`10–70 s`)** | `B2` | `13.58 ± 0.12` | `25.00 ± 0.01` | `0.00 ± 0.00` | All 3 classes meet targets on `P1/P2/P3` |
| **Delay Degraded (`38–60 s`)** | `B0` | `50.13 ± 0.12` | `5.33 ± 0.43` | `0.57 ± 0.04` | Shared `P1` delay collapses Bulk & Interactive |
| **Delay Degraded (`38–60 s`)** | `B1` | `60.04 ± 18.26` | `24.97 ± 0.00` | `0.00 ± 0.00` | Fixed `P1` suffers high Interactive RTT |
| **Delay Degraded (`38–60 s`)** | `B2` | **`25.63 ± 0.07`** | **`24.99 ± 0.02`** | **`0.00 ± 0.00`** | Moves Interactive to `P4` in `3.84–4.86 s`, `0` recovery flaps |
| **Bandwidth (`38–60 s`)** | `B2` | `13.76 ± 0.06` | **`24.99 ± 0.00`** | `0.00 ± 0.00` | Moves Bulk `P2 -> P4` when `s1–s3` drops to `10 Mbps` |
| **Loss (`38–60 s`)** | `B2` | `13.57 ± 0.21` | `25.02 ± 0.01` | **`0.00 ± 0.00`** | Moves Sensor `P3 -> P4` when `s1–s4` rises to `5%` loss |
| **Infeasible (`5 ms` RTT)** | `B2` | `16.34 ± 1.45` (`DEGRADED`) | `24.99 ± 0.01` | `0.00 ± 0.00` | Explicit `DEGRADED` status across 3 runs; Bulk & Sensor unaffected |

Plots and tables: [results/m4-final/README.md](results/m4-final/README.md), [summary_metrics.csv](results/m4-final/summary_metrics.csv), [compare_steady.png](results/m4-final/compare_steady.png), [compare_delay.png](results/m4-final/compare_delay.png), [time_series_delay.png](results/m4-final/time_series_delay.png), [delay_b2_run01_evidence/](results/m4-final/delay_b2_run01_evidence/), and [infeasible_b2_evidence/](results/m4-final/infeasible_b2_evidence/).

### Project Plan & Design Documents (`docs/`)

- **Project Schedule & Task Plan:** [English PDF](docs/Project_Schedule_and_Task_Plan_EN.pdf) | [中文 PDF](docs/Project_Schedule_and_Task_Plan_CN.pdf)
- **Detailed Design & Implementation Guide:** [English PDF](docs/Detailed_Design_and_Implementation_Guide_EN.pdf) | [中文 PDF](docs/Detailed_Design_and_Implementation_Guide_CN.pdf)
- **Pre-Configured SDN VM (`.ova`) Setup Guide:** [English PDF](docs/SDN_VM_Setup_Guide_EN.pdf) | [中文 PDF](docs/SDN_VM_Setup_Guide_CN.pdf)
- **AI Usage Log:** [docs/AI_Usage_Log.md](docs/AI_Usage_Log.md)

Qingyuan's [controller handoff](results/controller_evidence/README.md) and [M4 OpenFlow evidence](results/controller_evidence/m4/README.md) document the low-level OpenFlow 1.3 barrier transactions, port deltas, and convergence breakdown.

---

## 2. Repository Structure & Team Ownership

```text
advcomm-topic8-sdn/
├── README.md                     # English README (default)
├── README.zh-CN.md               # Chinese README
├── requirements.txt              # Python packages (os-ken==3.1.0, requests, matplotlib, numpy)
├── env_check.sh                  # Asma: Verify Mininet, OVS, tc, iperf3, and Python versions
├── config/
│   ├── policies.json             # Andrew: Application QoS classes and routing modes (B0/B1/B2)
│   └── scenarios.json            # Asma: Baseline link profiles and dynamic test scenarios
├── topology/
│   ├── topology.py               # Asma: Deterministic 6-switch, 6-host, 14-link TCLink topology
│   ├── link_control.py           # Asma: Runtime tc bandwidth/delay/loss control + HTTP 200 notification
│   └── reset_network.sh          # Asma: Clean Mininet/OVS teardown check
├── controller/
│   ├── controller.py             # Qingyuan: Main OS-Ken OpenFlow 1.3 controller
│   ├── topology_state.py         # Qingyuan: LLDP discovery, host map, and 1 s port-stats polling
│   ├── flow_manager.py           # Qingyuan: Proxy ARP, 5-tuple rules, cookies, and reconciliation
│   └── path_migration.py         # Qingyuan: Barrier-ordered path migration with 1 s drain & cleanup
├── policy/
│   ├── routing_policy.py         # Andrew: Feasibility filter, 24-assignment ranker, and hysteresis
│   ├── policy_api.py             # Andrew: Northbound REST endpoints (/topology, /routes, /policies, /link-events)
│   └── policy_client.py          # Andrew: CLI client to inspect routes or update class thresholds
├── workloads/
│   ├── probes.py                 # Fuyuan: Pinned UDP branch probes (ports 6001-6004) + host relay
│   ├── interactive_udp.py        # Fuyuan: UDP request/reply workload (port 5001)
│   ├── bulk_iperf.py             # Fuyuan: iperf3 TCP transfer wrapper (port 5002)
│   ├── iperf_clock.py            # Fuyuan: Native libiperf.so.0 start-timestamp callbacks
│   └── sensor_udp.py             # Fuyuan: Sequenced UDP sensor workload (port 5003)
├── scripts/
│   ├── experiment_controller.py  # Integrated OS-Ken controller + RoutingPolicyEngine + REST API (:8080)
│   ├── experiment_network.py     # Isolated Mininet/controller/process launcher
│   ├── experiment_checks.py      # Automated pass/check gates for all 6 scenarios & B0/B1/B2
│   ├── run_experiments.py        # Automated runner for smoke, steady, delay, bandwidth, loss, infeasible
│   ├── analyze.py                # Metric aggregation (mean/SD/p50/p95) and comparison plot generator
│   ├── observe_controller.py     # Qingyuan: Live OVS transit-port counter recorder during runs
│   ├── summarize_controller_run.py # Qingyuan: Controller flow-rule, port-delta & convergence extractor
│   ├── live_demo.py              # Single-terminal staged Live Demo console + 7-stage guided showcase
│   └── demo_commands.sh          # Team: Step-by-step Live Demo & clean-room command cheat sheet
├── tests/                        # 31 unit tests (policy, UDP co-location, REST API, topology, barrier migration)
├── results/
│   ├── m4-final/                 # Final 27-run B0/B1/B2 tables, checks.json, PNG plots & flow evidence
│   └── controller_evidence/      # Low-level OpenFlow migration & M4 convergence evidence
└── docs/                         # Consolidated AI Usage Log, design PDFs, and slide assets
```

| Member | Owned Area | Primary Branch |
|---|---|---|
| **Asma Thunnisa Syed** | Topology & runtime link control | `feat/asma-topology` |
| **Qingyuan Xue** | OS-Ken controller & OpenFlow 1.3 forwarding | `feat/qingyuan-controller` |
| **Andrew Yin** | Application policies & path-selection logic | `feat/andrew-policy` |
| **Fuyuan Cui** | Traffic workloads, probes & evaluation | `feat/fuyuan-workloads` |

---

## 3. Environment Setup

### Option A — Team Pre-Configured VirtualBox VM (Recommended)
1. Import the shared Ubuntu 24.04 LTS Server `.ova` into Oracle VirtualBox and start it (`group5sdn`).
2. Connect from Windows PowerShell or VS Code Remote-SSH:
   ```powershell
   ssh mininet@127.0.0.1 -p 2222
   ```
3. The Python virtual environment (`~/sdn-venv`) activates automatically on login. Clone over SSH (or pull latest `main`) and **upgrade `iperf3` to `3.18`** (see mandatory note below), then run `env_check.sh`:
   ```bash
   git clone git@github.com:Lunaeth/advcomm-topic8-sdn.git
   cd advcomm-topic8-sdn
   bash env_check.sh
   ```

### Important: Upgrade `iperf3` from Ubuntu 24.04's `3.16` to `3.18`
Ubuntu 24.04's default apt package (`iperf 3.16`) has a known multi-threading bug under paced TCP (`-b 25M`) where the server exits with `iperf3: select failed: Bad file descriptor` and the client hangs until timeout. Build `iperf 3.18` into `/usr/local` (updates both the `iperf3` binary and `libiperf.so.0` in ~30 s):

```bash
mkdir -p /tmp/iperf-build && cd /tmp/iperf-build
curl -fsSLO https://github.com/esnet/iperf/releases/download/3.18/iperf-3.18.tar.gz
tar -xzf iperf-3.18.tar.gz && cd iperf-3.18
./configure --prefix=/usr/local --without-openssl
make -j"$(nproc)" && sudo make install && sudo ldconfig
hash -r && iperf3 --version | head -n 1   # Expect: iperf 3.18
```

### Option B — Fresh Ubuntu 24.04 LTS Machine (Clean Reproduction Without VM Image)
```bash
sudo apt update && sudo apt install -y \
  mininet openvswitch-switch openvswitch-common \
  linux-modules-extra-$(uname -r) \
  iperf3 tcpdump iproute2 iputils-ping net-tools \
  git tmux curl nano python3-pip python3-venv python3-dev build-essential
sudo systemctl enable --now openvswitch-switch

# Upgrade iperf3 to 3.18 using the commands above, then create the venv:
python3 -m venv --system-site-packages ~/sdn-venv
source ~/sdn-venv/bin/activate
pip install --upgrade pip setuptools wheel
pip install -r requirements.txt
```

---

## 4. Running & Verifying the System

> **Automatic `~/sdn-venv` handoff under `sudo`:** Both `scripts/live_demo.py` and `scripts/run_experiments.py` automatically detect `~/sdn-venv/bin/python3` via `SUDO_USER` and re-exec themselves when invoked with plain `sudo python3 ...`. You do **not** need to export `PY="$(which python3)"`.

### A. Unit Tests & Loopback Smoke Check (No Mininet Required)
```bash
source ~/sdn-venv/bin/activate
python3 -m unittest discover -s tests -v                                      # Expect: Ran 31 tests ... OK
python3 scripts/run_experiments.py --scenario smoke --smoke-seconds 4 \
  --out results/raw/check-smoke                                               # Expect: LOCAL WORKLOADS PASS
```

### B. Interactive Live Demo

#### Recommended — Single-Terminal Staged Console (`scripts/live_demo.py`)
Automatically starts the integrated controller, Mininet topology, calibrated probes, host relay, and all three concurrent workloads (60-minute default duration), then opens an interactive menu with a built-in **7-stage guided showcase** (`[a]`):
```bash
sudo python3 scripts/live_demo.py --mode B2 --clean
# Or launch the 7-stage guided showcase immediately (press ENTER between stages):
sudo python3 scripts/live_demo.py --mode B2 --clean --auto --step
```

#### Manual 4-Terminal Reference (Raw CLI)
Use `scripts/experiment_controller.py` (which integrates Qingyuan's `MilestoneController`, Andrew's `RoutingPolicyEngine`, and the port `8080` REST API) rather than standalone `controller/controller.py`. Run `bash scripts/demo_commands.sh` for the full copy-paste cheat sheet:

1. **Terminal 1 — Integrated OS-Ken Controller + Policy REST API (`:8080`):**
   ```bash
   source ~/sdn-venv/bin/activate
   PYTHONPATH=. osken-manager --observe-links scripts/experiment_controller.py
   # Optional: set TOPIC8_EVIDENCE=<dir> (defaults to results/raw/live_demo)
   ```
2. **Terminal 2 — Mininet 6-Switch / 14-Link Topology + Branch Probes:**
   ```bash
   sudo python3 topology/topology.py
   # Inside `mininet>`, start the pinned branch probes so B2 moves from INITIALIZING to ACTIVE:
   # h4 python3 workloads/probes.py server --run-dir results/raw/live_demo/probes --max-seconds 600 &
   # h1 python3 workloads/probes.py client --run-dir results/raw/live_demo/probes --duration 540 --calibrate &
   ```
3. **Terminal 3 — Host Probe Relay:**
   ```bash
   # Use sudo python3 (or chown results/raw/live_demo) because probes server/client run as root inside Mininet
   sudo python3 workloads/probes.py relay --run-dir results/raw/live_demo/probes --max-seconds 600 --full-windows --after-calibration
   ```
4. **Terminal 4 — Inspect Routes, Trigger Runtime Link Changes, or Test Infeasible Policies:**
   ```bash
   # Inspect discovered topology, live probe metrics, and active class paths
   python3 policy/policy_client.py status

   # Example Scenario 4 link change (instructor may choose any core link or metric)
   sudo python3 topology/link_control.py --link s1-s2 --delay 20ms --direction both
   sudo python3 topology/link_control.py --link s1-s2 --delay 2ms  --direction both

   # Example Scenario 6 infeasible constraint check (explicit DEGRADED status)
   python3 policy/policy_client.py set interactive --max-rtt 5
   python3 policy/policy_client.py status
   python3 policy/policy_client.py set interactive --max-rtt 38
   ```

### C. Automated Reproducible Experiments & Analysis
`scripts/run_experiments.py` automatically switches into `~/sdn-venv` under `sudo python3` and launches `experiment_controller.py`, Mininet, probes, and all three concurrent workloads (always pass `--calibrate-probes` and do **not** pass `--team-refs`):

```bash
source ~/sdn-venv/bin/activate
sudo mn -c

# Valid --scenario choices: smoke | steady | delay | bandwidth | loss | infeasible
# Valid --mode choices:     B0 | B1 | B2
sudo python3 scripts/run_experiments.py --scenario steady --mode B2 --calibrate-probes --repeat 3 --out results/raw/repro/steady-B2
sudo mn -c
sudo python3 scripts/run_experiments.py --scenario delay  --mode B2 --calibrate-probes --repeat 3 --out results/raw/repro/delay-B2

# Aggregate CSV summaries, checks.json, and PNG plots across all collected runs:
sudo chown -R "$USER:$USER" results/raw/repro
python3 scripts/analyze.py results/raw/repro --out results/raw/repro-summary
```

### D. Cleanup After Every Run
```bash
sudo mn -c
```

---

## 5. Git Workflow & Course Compliance Rules

- **Branching:** Keep `main` runnable at all times. Develop on personal `feat/<name>-<module>` branches and merge verified changes into `main`.
- **Do Not Commit Large or Restricted Files:** Never commit `.ova`/`.vmdk` VM files, large `.pcap` captures, `results/raw/`, or `sdn-venv/` (excluded in `.gitignore`).
- **Code Comments:** Write all code comments in clear English.
- **AI Usage Policy:** Any permitted AI assistance (research, coding help, design advice, slides) must be logged in `docs/AI_Usage_Log.md`. **AI tools are strictly prohibited during the Live Demo / Q&A and in Individual Reports.**
