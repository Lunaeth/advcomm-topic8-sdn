# M1 workload and probe measurement format

Fuyuan Cui · MITS 5200G · Group 5 · Topic 8

The shared CSV and JSON Lines contract covers the three application workloads and all four branch probes. M1 implements the interactive profile. The remaining profiles define the interface for M2.

## Common fields and measurement profiles

Use one UTF-8 file per run, class and branch where applicable. Emit the eight common fields in the following order in CSV and use the same names and units as JSON keys. Append profile-specific fields after the common columns. Missing or unavailable values are empty CSV fields and JSON `null`. This distinguishes an unavailable observation from a measured zero.

| Field | Type | Definition |
| --- | --- | --- |
| `class_id` | string | `interactive`, `bulk`, `sensor` or `probe`. The first three are policy class IDs. `probe` identifies measurement traffic. |
| `mono_ts` | number, s | Packet send time, equal to `send_mono_ns / 1e9`, or the receiver's interval end for bulk. This uses the controller's seconds unit. |
| `seq` | positive integer or missing | Start at 1 within a UDP stream. Probe numbering is independent for each branch. Leave empty for a TCP interval. |
| `send_mono_ns` | integer, ns, or missing | Sender's monotonic timestamp immediately before sending the packet. Leave empty for a TCP interval. |
| `recv_mono_ns` | integer, ns, or missing | Local arrival of the matching echo for interactive/probe, or first unique sensor receipt at h6. Leave empty for missing replies/receipts and TCP intervals. |
| `payload_bytes` | nonnegative integer, bytes | UDP application bytes in the request, including its measurement header, or TCP application bytes delivered in the receiver interval. Transport, IP and Ethernet headers are excluded. |
| `rtt_ms` | number, ms, or missing | For completed echoes, `(recv_mono_ns - send_mono_ns) / 1_000_000` on the requesting host. Leave empty for timeouts, sensor packets and TCP intervals. |
| `lost` | integer, 0, 1 or missing | `0` means the measured delivery completed and `1` means it missed the deadline. The profile determines the direction. Leave empty when delivery cannot be established. |

| Profile and ports | Unit of one record | Measurement and additional fields |
| --- | --- | --- |
| `interactive` · h1 ↔ h4 · UDP 5001 | One request actually sent on h1 | `lost` measures a round trip. h1 times the first valid matching reply. |
| `bulk` · h2 → h5 · TCP 5002 | One iperf3 receiver interval | `seq`, both packet timestamps, `rtt_ms` and `lost` are null. Record `interval_s` and `goodput_mbps = payload_bytes * 8 / interval_s / 1e6`. Keep sender retransmissions as a separately sourced count. |
| `sensor` · h3 → h6 · UDP 5003 | One unique sequence sent by h3 | Reconcile the sent sequence ledger with unique h6 receipts, allowing the 100 ms reorder grace. `lost` measures forward loss. A duplicate counts once. A missing receiver log yields unknown loss. |
| `probe` · h1 ↔ h4 · UDP 6001–6004 | One request on one pinned branch | Record `branch_id` (P1–P4 in port order) and `forward_lost` (0, 1 or null). `lost` describes the echo transaction. Derive `forward_lost` from the sent IDs and h4 receipt evidence. If the request reached h4 and its echo was lost, `forward_lost=0`, `lost=1` and `rtt_ms=null`. |

Probe summaries use the latest 2 s of completed RTT measurements for p95 and the 5 s forward-delivery window for loss. Report the latter only with usable receiver evidence. Label same-path probe estimates used for bulk/sensor with their branch and window. Absolute monotonic times can be joined only across processes with a verified common clock origin. For a different VM or boot, compare times relative to each run's start.

## Interactive UDP prototype

On h1, `workloads/interactive_udp.py client` sends one 250-byte UDP payload every 2 ms to h4 on port 5001. On h4, the server echoes it from the same port. The first 16 bytes hold the sequence number and h1's send timestamp as unsigned 64-bit integers in network byte order. The remaining 234 bytes are padding. The client port is ephemeral. At 500 packets/s the nominal request load is 1.0 Mbit/s. The per-request echo deadline defaults to 250 ms and can be set with `--timeout-ms`.

Each sent request produces one record in sequence order after its window closes. Select CSV or JSON Lines with the `--log` filename extension and choose a fresh filename for each run. Reordered replies are matched by sequence and send time. Duplicate, late, wrong-source and malformed replies are ignored. Multiple requests can be in flight. After a scheduling stall, the sender skips elapsed send slots and reports the actual number sent.

These two illustrative records show a 9.25 ms success followed by a timeout.

```csv
class_id,mono_ts,seq,send_mono_ns,recv_mono_ns,payload_bytes,rtt_ms,lost
interactive,12.0,1,12000000000,12009250000,250,9.25,0
interactive,12.002,2,12002000000,,250,,1
```

```jsonl
{"class_id":"interactive","mono_ts":12.0,"seq":1,"send_mono_ns":12000000000,"recv_mono_ns":12009250000,"payload_bytes":250,"rtt_ms":9.25,"lost":0}
{"class_id":"interactive","mono_ts":12.002,"seq":2,"send_mono_ns":12002000000,"recv_mono_ns":null,"payload_bytes":250,"rtt_ms":null,"lost":1}
```

The packet records are evidence for the project's existing `/probe-metrics` and `route_decisions.jsonl` interfaces. Those interfaces have their own formats in the detailed design guide.

## Per-second and whole-run statistics

Client stdout is JSON Lines. Each `interval` row groups requests by actual send time in `[from_s, to_s)`, relative to the run start. The row is printed after the echo deadline for that window. A shorter final interval uses its actual duration. The `total` row includes the start time, duration and deadline.

- `loss_pct` is `100 * lost / sent`. It measures unfinished echo transactions. A missing echo can arise on either leg.
- `p50_rtt_ms` and `p95_rtt_ms` use nearest rank on successful RTTs. With no successful echoes, both are `null`. A bin with no sends also has a `null` loss percentage.
- `echo_goodput_mbps` is `received * 250 * 8 / window_seconds / 1_000_000`. It counts one payload for each completed request. The script returns a nonzero exit status if no valid echo arrives during the run.

## Verify the clock on the VM

Run from the repository root in the active project environment. To retain the output of the existing VM check and run the isolated calibration, use the following commands.

```bash
bash env_check.sh --save
sudo "$VIRTUAL_ENV/bin/python3" scripts/check_m1_rtt.py
```

The team's script writes `results/env_versions.txt`. Keep a copy per machine when comparing versions. The calibration command uses the team's virtual environment, which imports the system Mininet package.

Compare the OS, kernel, Mininet, OVS, tc, iperf3, tcpdump, Python and OS-Ken versions with Asma's environment log. Retain both logs as evidence for the two-machine reproduction. Hostnames and collection timestamps identify the individual runs.

The check reads the interactive endpoints and service port from `config/policies.json`, and their IP/MAC assignments from `config/scenarios.json`. It starts the two Mininet host namespaces on a dedicated direct link, applies `netem` to each host's egress interface, reads both kernel queue settings back and runs five pings before each two-second UDP test. One request traverses one delayed egress on the way out and another on the way back.

| Per-direction delay | Expected RTT | Measurement to inspect |
| --- | --- | --- |
| 2 ms | About 4 ms | Baseline median at h1 |
| 12 ms | About 24 ms | Changed median at h1 |
| Increase of 10 ms each way | Increase of about 20 ms | Difference between the two medians |

The local calibration uses a tolerance of 5 ms for each median and for the change, with at least 50 valid echoes in each profile. This is an engineering check for VM timing. The project separately defines a 30 ms p95 target for the interactive flow in the later steady-state experiment.

The final line reports `PASS` or `CHECK` and the evidence directory under `results/raw/m1-rtt-*`. Inspect `check.json` for the two medians and their difference. Both profile directories contain `interactive.csv`, `stats.jsonl`, `ping.txt` and `qdisc.txt`. If calibration falls outside tolerance, compare the qdisc readbacks, ping RTTs and UDP records before reporting a result. The repository ignores `results/raw/`. To share a compact verification record, copy the completed run's `check.json` to `results/m1_rtt_fuyuan.json`.

## Run on the shared six-switch topology

Once the team's controller and topology are running, confirm that their rules carry requests to UDP destination 5001 and replies from UDP source 5001. Start Mininet from the repository root and enter these commands at its prompt. Use a fresh log filename on a repeat.

```text
mininet> h1 ping -c 3 10.0.0.4
mininet> h4 ping -c 3 10.0.0.1
mininet> h4 python3 workloads/interactive_udp.py server > /tmp/group5-m1-echo.log 2>&1 & m1_echo_pid=$!
mininet> h4 cat /tmp/group5-m1-echo.log
mininet> h1 python3 workloads/interactive_udp.py client --duration 5 --log results/raw/m1-project-01/interactive.csv
mininet> h4 kill "$m1_echo_pid"
```

The server's ready line is `Listening on 10.0.0.4:5001`. Save the client total and packet file for this topology. With both directions confirmed on P1, the design's nominal unloaded RTT is about 9 ms. Queueing and VM scheduling can increase the measured value. Independently retain the six controller connection records and the team's core-link delay-change readback for the group M1 sign-off.
