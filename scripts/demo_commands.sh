#!/usr/bin/env bash
# MITS 5200G Group 5 — Topic 8: Application-Aware Routing with SDN
# Live Demo & Clean-Room Command Reference (Ubuntu 24.04 VM with ~/sdn-venv and iperf 3.18).
#
# Run `bash scripts/demo_commands.sh` to print the step-by-step commands, or open this file
# and copy commands terminal by terminal during the interactive Live Demo.

cat <<'EOF'
================================================================================
MITS 5200G Group 5 — Topic 8 Live Demo & Clean-Room Command Cheat Sheet
================================================================================

[0] PRE-FLIGHT CHECK (run once, before starting the controller or topology)
--------------------------------------------------------------------------------
cd ~/advcomm-topic8-sdn
source ~/sdn-venv/bin/activate
bash env_check.sh                        # Verify Mininet, OVS, sch_netem, iperf 3.18, os-ken
python3 -m unittest discover -s tests -v # Expect: Ran 31 tests ... OK
sudo mn -c                               # Run once while the network is stopped; removes old OVS bridges.

================================================================================
PART A — STAGED INTERACTIVE LIVE DEMO (Recommended: Single-Terminal Console)
================================================================================
cd ~/advcomm-topic8-sdn
# live_demo.py automatically switches into ~/sdn-venv even under plain sudo python3.
sudo python3 scripts/live_demo.py --mode B2 --clean
# Or launch the 7-stage guided showcase right away (press ENTER between stages):
sudo python3 scripts/live_demo.py --mode B2 --clean --auto --step

================================================================================
PART A2 — MANUAL 4-TERMINAL LIVE DEMO (Raw Commands Reference)
================================================================================

[Terminal 1] Integrated OS-Ken Controller + Policy Engine + REST API (:8080)
--------------------------------------------------------------------------------
cd ~/advcomm-topic8-sdn
source ~/sdn-venv/bin/activate
rm -rf results/raw/live_demo && mkdir -p results/raw/live_demo
PYTHONPATH=. TOPIC8_EVIDENCE="$PWD/results/raw/live_demo" \
  osken-manager --observe-links scripts/experiment_controller.py
# Note: TOPIC8_EVIDENCE defaults to results/raw/live_demo if omitted.

[Terminal 2] Mininet Topology (6 Switches, 6 Hosts, 14 Links) + Workloads
--------------------------------------------------------------------------------
cd ~/advcomm-topic8-sdn
sudo python3 topology/topology.py

# Once inside the `mininet>` prompt, wait ~3 s for LLDP discovery, then run:
mininet> pingall
# Do NOT pre-create probes/, bulk/, or sensor/ subdirectories; each server creates its own fresh folder (exist_ok=False).

# Start pinned UDP branch probes (P1-P4) so B2 moves from INITIALIZING -> ACTIVE:
mininet> h4 python3 workloads/probes.py server --run-dir results/raw/live_demo/probes --max-seconds 600 &
mininet> h1 python3 workloads/probes.py client --run-dir results/raw/live_demo/probes --duration 540 --calibrate &

# Start the 3 concurrent application flows (Interactive UDP 5001, Bulk TCP 5002, Sensor UDP 5003):
mininet> h4 python3 workloads/interactive_udp.py server --bind 10.0.0.4 --port 5001 &
mininet> h5 python3 workloads/bulk_iperf.py server --bind 10.0.0.5 --port 5002 --run-dir results/raw/live_demo/bulk --max-seconds 600 &
mininet> h6 python3 workloads/sensor_udp.py server --bind 10.0.0.6 --port 5003 --peer 10.0.0.3 --run-dir results/raw/live_demo/sensor --max-seconds 600 &
mininet> h1 python3 workloads/interactive_udp.py client --bind 10.0.0.1 --peer 10.0.0.4 --port 5001 --duration 300 --log results/raw/live_demo/interactive.csv &
mininet> h2 python3 workloads/bulk_iperf.py client --bind 10.0.0.2 --peer 10.0.0.5 --port 5002 --duration 300 --rate-mbps 25 --run-dir results/raw/live_demo/bulk &
mininet> h3 python3 workloads/sensor_udp.py client --bind 10.0.0.3 --peer 10.0.0.6 --port 5003 --duration 300 --run-dir results/raw/live_demo/sensor &

[Terminal 3] Host-Namespace Probe Relay (posts branch RTT/loss to 127.0.0.1:8080)
--------------------------------------------------------------------------------
cd ~/advcomm-topic8-sdn
# Use sudo python3 (or chown results/raw/live_demo) because probes server/client run as root inside Mininet.
sudo python3 workloads/probes.py relay --run-dir results/raw/live_demo/probes --max-seconds 600 --full-windows --after-calibration

[Terminal 4] Live Demo Control Console (Inspect Routes, Flow Tables & Link Changes)
--------------------------------------------------------------------------------
cd ~/advcomm-topic8-sdn

# 1) Inspect discovered topology, live branch metrics, and current class routes (P1/P2/P3):
python3 policy/policy_client.py status
python3 policy/policy_client.py policies

# 2) Verify OpenFlow 1.3 counters on core transit switches (s2=P1, s3=P2, s4=P3, s5=P4):
for sw in s1 s2 s3 s4 s5 s6; do echo "=== $sw ==="; sudo ovs-ofctl -O OpenFlow13 --no-names dump-flows "$sw"; done

# VERIFIED confirms the kernel settings. Check the HTTP notification and the confirmed route separately.
# 3) Scenario 4 — Degrade P1 delay (2 ms -> 20 ms); interactive moves P1 -> P4 within ~3-5 s:
sudo python3 topology/link_control.py --link s1-s2 --delay 20ms --direction both
python3 policy/policy_client.py status

# 4) Scenario 5 — Restore P1 delay (20 ms -> 2 ms); non-revertive Tier 2 keeps P4 with 0 flapping:
sudo python3 topology/link_control.py --link s1-s2 --delay 2ms --direction both

# 5) Instructor-Chosen Link Variations (any core link / metric):
#    Bandwidth drop on P2 (60 Mbps -> 10 Mbps) -> bulk moves P2 -> P4:
sudo python3 topology/link_control.py --link s1-s3 --bw 10 --direction both
sudo python3 topology/link_control.py --link s1-s3 --bw 60 --direction both
#    Packet loss spike on P3 (0% -> 5%) -> sensor moves P3 -> P4:
sudo python3 topology/link_control.py --link s1-s4 --loss 5 --direction both
sudo python3 topology/link_control.py --link s1-s4 --loss 0 --direction both

# 6) Scenario 6 — Unmet / Infeasible Policy Constraint (explicit DEGRADED report):
python3 policy/policy_client.py set interactive --max-rtt 5
python3 policy/policy_client.py status
python3 policy/policy_client.py set interactive --max-rtt 38

# 7) Inspect structured policy decision log:
tail -n 20 results/raw/live_demo/route_decisions.jsonl

================================================================================
PART B — AUTOMATED REPRODUCIBLE EXPERIMENTS (Single Terminal)
================================================================================
cd ~/advcomm-topic8-sdn
source ~/sdn-venv/bin/activate

# 1) Loopback workload smoke check (~8 s, no sudo required):
python3 scripts/run_experiments.py --scenario smoke --smoke-seconds 4 --out results/raw/check-smoke

# 2) Single-scenario Mininet runs (auto-switches into ~/sdn-venv under sudo python3):
sudo mn -c && sudo python3 scripts/run_experiments.py --scenario steady     --mode B2 --calibrate-probes --repeat 3 --out results/raw/repro/steady-B2
sudo mn -c && sudo python3 scripts/run_experiments.py --scenario delay      --mode B2 --calibrate-probes --repeat 3 --out results/raw/repro/delay-B2
sudo mn -c && sudo python3 scripts/run_experiments.py --scenario bandwidth  --mode B2 --calibrate-probes --repeat 1 --out results/raw/repro/bandwidth-B2
sudo mn -c && sudo python3 scripts/run_experiments.py --scenario loss       --mode B2 --calibrate-probes --repeat 1 --out results/raw/repro/loss-B2
sudo mn -c && sudo python3 scripts/run_experiments.py --scenario infeasible --mode B2 --calibrate-probes --repeat 1 --out results/raw/repro/infeasible-B2

# 3) Aggregate metrics and generate comparison PNG plots:
sudo chown -R "$USER:$USER" results/raw/repro
python3 scripts/analyze.py results/raw/repro --out results/raw/repro-summary

# 4) Always clean up Mininet after finishing:
sudo mn -c
EOF
