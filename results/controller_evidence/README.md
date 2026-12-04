# Qingyuan's controller handoff

For the December 4 integrated controller measurements, start with the [M4 evidence](m4/README.md). The sections below document the independent November 29 forwarding tests and their original inputs.

The six-switch controller discovers core ports with LLDP, answers ARP on the requesting host's access port, requests port statistics at a target interval of one second, and installs symmetric rules for the three application classes and four pinned probes.

| Traffic | Forward match | Return match | Cookie | Branch in the fixed test |
|---|---|---|---|---|
| Interactive, h1 ↔ h4 | UDP destination 5001 | UDP source 5001 | `0x31` | P1 via s2 |
| Bulk, h2 ↔ h5 | TCP destination 5002 | TCP source 5002 | `0x32` | P2 via s3 |
| Sensor, h3 ↔ h6 | UDP destination 5003 | UDP source 5003 | `0x33` | P3 via s4 |
| Four branch probes, h1 ↔ h4 | UDP destination 6001–6004 | UDP source 6001–6004 | `0x21`–`0x24` | One probe per branch, including P4 via s5 |

Rules also match the ingress port, IPv4 endpoints, and transport protocol. Leaving the client port open lets the iperf3 control and data connections use different ephemeral ports.

## Connecting Andrew's policy and Fuyuan's probes

- The normal controller starts in the mode in `config/policies.json`. In B2 it installs diagnostic ICMP and pinned probe rules immediately. Application routes start when the policy supplies a decision. In B1 it accepts the first selection per class and keeps it. B0 uses a common P1 path.
- Inside the OS-Ken process, the policy adapter can call `controller.topology.snapshot()` to read connected switches, reciprocal core links, configured host attachments and sampled port counters. Each counter row has its own monotonic timestamp. The link's `bw_mbps` is the baseline configured capacity. Live capacity changes require Asma's verified link event. Fuyuan's probe summaries supply p95 RTT and forward loss.
- The controller currently accepts a preselected path through `controller.queue_class_path(class_id, branch)`, for example `("interactive", "P4")`. It serializes switch updates, retaining the latest pending decision for each class. The call queues work. Read `controller.flows.migration_status()` for the latest transaction and `controller.assignments` for the current published mapping. The `complete` event reports the confirmed branch after cleanup. A failed change records its reason and the confirmed restored branch, if available. The controller logs monotonic timestamps for install requests and barrier confirmations.
- The merged experiment entry point now connects these components through `scripts/experiment_controller.py`. See the [integrated run command](../../README.md#run-the-integrated-delay-experiment). Andrew owns the policy, Fuyuan owns the probes and workloads, and Asma owns the topology and link changes.

## Reproduce the independent checks

Use a Linux VM with Mininet, OVS and the project Python environment active. In the merged repository set `ACN_TEST_TOPOLOGY=topology/topology.py` in the checker terminal. To reproduce the exact November 29 topology revision in a second checkout, use the commands below.

```sh
git fetch origin feat/asma-topology
git worktree add --detach ../asma-controller-test 35d2ffce1d24e30b5f5c8dfc0acbc61a3ae5028f
export ACN_TEST_TOPOLOGY=../asma-controller-test/topology/topology.py
```

Activate the same virtual environment in both terminals.

**Fixed three-path forwarding.** Start the controller in terminal 1. The explicit override supplies the expected baseline assignment for this independent test. A normal team B1 run obtains its initial selection from Andrew's ranker.

```sh
ACN_FIXED_BASELINE=B1 ACN_TOPOLOGY_SNAPSHOT=/tmp/acn-port-view.json \
  osken-manager --observe-links controller/controller.py
```

In terminal 2, run the checker. It starts and tears down Asma's topology. It uses short TCP/UDP echo exchanges on the service ports to identify the forwarding rules that carried traffic.

```sh
sudo "$(command -v python3)" scripts/check_m2_controller.py --mode B1 \
  --topology "$ACN_TEST_TOPOLOGY" --snapshot /tmp/acn-port-view.json
```

**Default B2 before the first policy decision.** Stop terminal 1's controller. Start it again with the snapshot option alone and run the same checker with `--mode B2`. All four probes should work and the application cookies should still be absent. The original M1 check can also run against this controller.

```sh
sudo "$(command -v python3)" scripts/check_m1_controller.py --topology "$ACN_TEST_TOPOLOGY"
```

**One controller-driven route change.** Stop the running controller first. This checker launches its own local OS-Ken process. Its private fixture supplies the initial three assignments through the controller queue, then requests Interactive P1 → P4 while all seven streams run. Use a fresh evidence directory.

```sh
sudo "$(command -v python3)" scripts/check_m3_controller.py \
  --topology "$ACN_TEST_TOPOLOGY" --evidence ./m3-local-evidence
python -m unittest discover -s tests -v
```

## Measurement records

The tests ran on local Kali 2025.4 with OS-Ken 3.1.0, Mininet 2.3.0 and OVS 4.0.0. The measurements cover forwarding, controller timing and rule isolation. The team's application service objectives require the full workload and probe trials on Ubuntu.

| Check | Observed result |
|---|---|
| M1 regression | h1 received all 3 replies from h4. Each P1 directional ICMP counter increased by 3. |
| B0 forwarding control | All three service streams used P1. Each of the three streams and four pinned probes received 8 of 8 echoes. |
| Fixed P1/P2/P3 inputs | Six switches, eight reciprocal core links and six hosts. In the final passing run, pingall returned 30/30. All seven streams received 8/8 replies with 1.080 s of overlap. All 42 expected directional service/probe rules carried packets. The last sampled intervals at the eight transit ports were 1.175–1.177 s. |
| Default B2 awaiting a decision | The final run returned 30/30 pings. All four probes ran on their designated branches before any application rule was installed. |
| Interactive P1 → P4 | Eight barrier replies matched the originating switch connection and transaction ID. The ingress phase was confirmed about 14 ms after staging began. Old-rule cleanup began 1.092 s after the ingress switch. No Interactive rule remained on s2, and the new s5 counters gained five packets in each direction in the post-move observation. |
| Other traffic during the move | Among exchanges sent and completed inside the measured transition, Interactive returned 13/13, Bulk 6/6 and Sensor 14/14. The four probe rulesets and the other two application rulesets retained their lifetimes. The largest P1 probe completion gap overlapping the transition was 636 ms. |
| Unit regressions | All 11 checks passed. They cover path discovery, resets and multipart counters, matching barrier replies, and recovery from partial updates using simulated datapaths. |

Two earlier final-code B1 attempts returned 29/30, once for h4 → h3 and once for h3 → h5. A development-build B2 attempt returned 28/30. The project config and queue readback specify 0.5% loss on s1–s2 in each direction. The runs do not establish the cause of each missed reply. All attempts are listed in the measurements file.

- [Measurements and run history](measurements.json) includes the input hashes, ping results, per-service rule counters, sampled transit ports, barrier transaction and test results.
- [OpenFlow tables before and after the move](move-flow-tables.txt) show Interactive's old and new locations alongside the other two classes and the four probes.
