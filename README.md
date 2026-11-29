# MITS 5200G — Group 5 · Topic 8: Application-Aware Routing with SDN

**English** | [简体中文](README.zh-CN.md)

> **Course:** MITS 5200G Advanced Communication Networks (Fall 2026)  
> **Repository:** `https://github.com/Lunaeth/advcomm-topic8-sdn`  
> **Status:** Active Development (Stage 1 — Environment & Interface Freeze)

## 1. Project Overview

This project implements an application-aware Software-Defined Networking (SDN) system in **Mininet** using **Open vSwitch (OpenFlow 1.3)** and a custom Python **OS-Ken** controller. Instead of sending all flows over one shortest path, the controller classifies three concurrent applications by transport protocol and port number and routes each flow across a distinct path that meets its bandwidth, delay, and packet-loss targets. A fourth branch (`P4`) serves as an eligible backup path when network conditions change.

### Network & Traffic Summary

- **Topology:** 1 external controller (`c0`), 6 OVS switches (`s1–s6`, DPIDs `1–6`), 6 hosts (`h1–h6`), and 14 bidirectional data links (6 access links + 8 inter-switch links).
- **Four Core Branches:**
  - `P1` (`s1 - s2 - s6`): 20 Mbps, 2 ms/link, 0.5% loss on `s1–s2` (~9 ms base RTT) — initial Interactive path
  - `P2` (`s1 - s3 - s6`): 60 Mbps, 12 ms/link, 0% loss (~49 ms base RTT) — initial Bulk TCP path
  - `P3` (`s1 - s4 - s6`): 15 Mbps, 3 ms/link, 0% loss (~13 ms base RTT) — initial Sensor UDP path
  - `P4` (`s1 - s5 - s6`): 40 Mbps, 5 ms/link, 0% loss (~21 ms base RTT) — eligible backup path
- **Three Concurrent Application Classes:**

| Application Class | Endpoints | Protocol & Port | Target Service Objective |
|---|---|---|---|
| **Interactive messages** | `h1 (10.0.0.1) <-> h4 (10.0.0.4)` | UDP `5001` | `p95 RTT <= 30 ms`, loss `<= 1%`, goodput `>= 0.9 Mbps` |
| **Bulk data transfer** | `h2 (10.0.0.2) -> h5 (10.0.0.5)` | TCP `5002` (`iperf3`) | Receiver goodput `>= 20 Mbps`, RTT `<= 100 ms`, probe loss `<= 1%` |
| **Sensor data** | `h3 (10.0.0.3) -> h6 (10.0.0.6)` | UDP `5003` | Forward loss `<= 0.2%`, `p95 RTT <= 60 ms`, goodput `>= 0.18 Mbps` |
| **Branch probes** | `h1 <-> h4` (pinned to `P1–P4`) | UDP `6001–6004` | Continuous 2 s RTT & 5 s forward-loss monitoring |

### Project Plan & Detailed Design Documents (`docs/`)

- **Project Schedule & Task Plan:** [English PDF](docs/Project_Schedule_and_Task_Plan_EN.pdf) | [中文 PDF](docs/Project_Schedule_and_Task_Plan_CN.pdf)
- **Detailed Design & Implementation Guide:** [English PDF](docs/Detailed_Design_and_Implementation_Guide_EN.pdf) | [中文 PDF](docs/Detailed_Design_and_Implementation_Guide_CN.pdf)
- **Pre-Configured SDN VM (`.ova`) Setup Guide:** [English PDF](docs/SDN_VM_Setup_Guide_EN.pdf) | [中文 PDF](docs/SDN_VM_Setup_Guide_CN.pdf)
- **AI Usage Log:** [docs/AI_Usage_Log.md](docs/AI_Usage_Log.md)

Qingyuan's [controller handoff and measured forwarding results](results/controller_evidence/README.md) include the policy integration point and commands for rerunning the controller checks.

---

## 2. Repository Structure & Team Ownership

```text
advcomm-topic8-sdn/
├── README.md                     # English README (default)
├── README.zh-CN.md               # Chinese README
├── requirements.txt              # Python packages (os-ken, requests, matplotlib, numpy)
├── env_check.sh                  # Asma: Verify Mininet, OVS, tc, iperf3, and Python versions
├── config/
│   ├── policies.json             # Andrew: Application QoS classes and routing modes (B0/B1/B2)
│   └── scenarios.json            # Asma: Baseline link profiles and dynamic test scenarios
├── topology/
│   ├── topology.py               # Asma: Deterministic 6-switch, 6-host, 14-link TCLink topology
│   └── link_control.py           # Asma: Runtime tc bandwidth/delay/loss control + readback
├── controller/
│   ├── controller.py             # Qingyuan: Main OS-Ken OpenFlow 1.3 controller & WSGI hook
│   ├── topology_state.py         # Qingyuan: LLDP discovery, host map, and 1 s port-stats polling
│   └── flow_manager.py           # Qingyuan: Proxy ARP, 5-tuple rules, cookies, and barrier updates
├── policy/
│   ├── routing_policy.py         # Andrew: Feasibility filter, 24-assignment ranker, and hysteresis
│   ├── policy_api.py             # Andrew: Northbound REST endpoints (/topology, /routes, /policies, /link-events)
│   └── policy_client.py          # Andrew: CLI client to inspect routes or update class thresholds
├── workloads/
│   ├── probes.py                 # Fuyuan: Pinned UDP branch probes (ports 6001-6004)
│   ├── interactive_udp.py        # Fuyuan: UDP request/reply workload (port 5001)
│   ├── bulk_iperf.py             # Fuyuan: iperf3 TCP transfer wrapper (port 5002)
│   └── sensor_udp.py             # Fuyuan: Sequenced UDP sensor workload (port 5003)
├── scripts/
│   ├── run_experiments.py        # Fuyuan: Automated runner for Scenarios 1-6 & B0/B1/B2 modes
│   ├── analyze.py                # Fuyuan: Metric aggregation (mean/SD/p95) and chart generation
│   └── demo_commands.sh          # Team: Step-by-step live-demo command reference
├── results/                      # Summary CSV tables, flow-table evidence, and final plots
└── docs/                         # Consolidated AI Usage Log and design notes
```

| Member | Owned Area | Primary Branch |
|---|---|---|
| **Asma Thunnisa Syed** | Topology & runtime link control | `feat/asma-topology` |
| **Qingyuan Xue** | OS-Ken controller & OpenFlow 1.3 forwarding | `feat/qingyuan-controller` |
| **Andrew Yin** | Application policies & path-selection logic | `feat/andrew-policy` |
| **Fuyuan Cui** | Traffic workloads, probes & evaluation | `feat/fuyuan-workloads` |

---

## 3. Environment Setup

### Option A — Team Pre-Configured VirtualBox VM (Recommended for Team Development)
1. Import the shared Ubuntu 24.04 LTS Server `.ova` into Oracle VirtualBox and start it (`group5sdn`).
2. Connect from Windows PowerShell or VS Code Remote-SSH:
   ```powershell
   ssh mininet@127.0.0.1 -p 2222
   ```
3. The Python virtual environment (`~/sdn-venv`) activates automatically on login. Configure your Git identity and GitHub SSH key (see [SDN_VM_Setup_Guide_EN.pdf](docs/SDN_VM_Setup_Guide_EN.pdf)), then clone over SSH and verify your environment:
   ```bash
   git clone git@github.com:Lunaeth/advcomm-topic8-sdn.git
   cd advcomm-topic8-sdn
   bash env_check.sh
   ```

### Option B — Fresh Ubuntu 24.04 LTS Machine (Clean Reproduction Without VM Image)
```bash
# Install system networking tools and kernel netem modules
sudo apt update && sudo apt install -y \
  mininet openvswitch-switch openvswitch-common \
  linux-modules-extra-$(uname -r) \
  iperf3 tcpdump iproute2 iputils-ping net-tools \
  git tmux curl nano python3-pip python3-venv python3-dev build-essential
sudo systemctl enable --now openvswitch-switch

# Create Python virtual environment sharing system Mininet packages
python3 -m venv --system-site-packages ~/sdn-venv
source ~/sdn-venv/bin/activate
pip install --upgrade pip setuptools wheel
pip install -r requirements.txt
```

---

## 4. Running the System (Planned Entry Commands)

> *Commands below reflect our agreed module interfaces and will be verified step by step across Milestones M1–M3.*

1. **Terminal 1 — Start the OS-Ken Controller (OpenFlow 1.3 + LLDP discovery):**
   ```bash
   osken-manager --observe-links controller/controller.py
   ```
2. **Terminal 2 — Start the 6-Switch / 14-Link Mininet Topology:**
   ```bash
   sudo python3 topology/topology.py
   ```
3. **Terminal 3 — Inspect Routes, Trigger Runtime Link Changes, or Run Experiments:**
   ```bash
   # Check discovered topology and active route assignments
   python3 policy/policy_client.py status

   # Example Scenario 4 link change (instructor can choose any core link or metric)
   sudo python3 topology/link_control.py --link s1-s2 --delay 20ms --direction both

   # Example Scenario 6 infeasible constraint check
   python3 policy/policy_client.py set interactive --max-rtt 5

   # Automated experiment runner and analysis
   sudo python3 scripts/run_experiments.py --mode B2 --scenario all
   python3 scripts/analyze.py
   ```
4. **Cleanup After Every Run:**
   ```bash
   sudo mn -c
   ```

---

## 5. Git Workflow & Course Compliance Rules

- **Branching:** Keep `main` runnable at all times. Develop on your personal `feat/<name>-<module>` branch and open a Pull Request to merge into `main`.
- **Do Not Commit Large or Restricted Files:** Never commit `.ova`/`.vmdk` VM files, large `.pcap` captures, or `sdn-venv/` (already excluded in `.gitignore`).
- **Code Comments:** Write all code comments in clear English.
- **AI Usage Policy:** Any permitted AI assistance (research, coding help, design advice, slides) must be logged immediately in `docs/AI_Usage_Log.md` using the course's 7-column format. **AI tools are strictly prohibited during the Live Demo / Q&A and in Individual Reports.**
