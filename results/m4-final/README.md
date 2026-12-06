# M4 experiment results

The formal matrix contains 27 independent Mininet runs. Each scenario and mode combination has three repetitions. All 27 runs passed their scenario-specific checks in `checks.json`.

| Scenario | Modes | Runs per mode |
| --- | --- | ---: |
| Steady traffic | B0, B1, B2 | 3 |
| Delay increase and restoration | B0, B1, B2 | 3 |
| Bandwidth reduction and restoration | B2 | 3 |
| Increased loss and restoration | B2 | 3 |
| Infeasible interactive RTT limit | B2 | 3 |

`trial_metrics.csv` has one row per run, window and traffic class. `summary_metrics.csv` reports the mean and sample standard deviation across runs for each metric, together with its observation count. `summary_steady.csv` is its steady-traffic subset. `time_series.csv` contains one-second measurements. Interactive RTT comes from application echoes, bulk goodput from the TCP receiver at h5, and sensor loss from the forward UDP ledger. The CSV source columns identify companion-probe measurements for other metrics.

## What the comparison shows

Each value below is the mean of three run-level measurements. For interactive RTT, each run contributes its own p95.

| Routing mode | Steady interactive p95 (ms) | Steady bulk goodput (Mbps) | Steady sensor loss (%) | Interactive p95 at 38–60 s in the delay test (ms) | Bulk goodput at 38–60 s (Mbps) |
| --- | ---: | ---: | ---: | ---: | ---: |
| B0 · all three classes on P1 | 27.32 | 16.14 | 0.536 | 50.13 | 5.33 |
| B1 · fixed P1/P2/P3 split | 13.52 | 24.99 | 0.000 | 60.04 | 24.97 |
| B2 · adaptive routing | 13.58 | 25.00 | 0.000 | 25.63 | 24.99 |

B0 passed its baseline forwarding checks even though its steady bulk goodput fell below 20 Mbps and sensor loss exceeded 0.2%. Splitting the classes across paths in B1 brought bulk goodput close to 25 Mbps. B1 kept interactive traffic on P1 after the delay increase. Its three interactive p95 values in the 38–60 s window were 81.12, 49.47 and 49.52 ms. B2 moved interactive traffic to P4 and kept the other classes on P2 and P3.

In B2, the first controller observation confirming interactive traffic on P4 came 3.850, 3.838 and 4.855 s after the link change was read back. The switch counters on s5 independently recorded interactive packets during 38–59 s in each run. All three recorded zero observed interactive path changes during recovery. The delay run-01 decision log records a calibrated routing threshold of 38 ms. The design target for interactive p95 is 30 ms. The 38–60 s B2 result met both thresholds.

## Infeasible scenario

The 24 steady, delay, bandwidth and loss runs come from the team results at `7c8ab06`. The three infeasible runs come from Fuyuan's VM batch `topic8-m4-infeasible-qd8LvXgc`. The team's earlier single-run functional check is retained in Git history at `7c8ab06:results/m4-final/checks.json`. Its original run path is recorded in `infeasible_b2_evidence/batch.json`; the three-run cohort supplies all infeasible rows and the corresponding figure in this directory.

Each run lasted 40 seconds. At 10 seconds, the runner requested a 5 ms interactive p95 RTT limit. Every run recorded the override, an explicit interactive `DEGRADED` decision and positive receiver goodput for both other classes during the override. The analysis windows are [1, 10) and [11, 40) seconds. The 5 ms override is evaluated using the policy event and decisions. The per-window service-target flags use the base policy thresholds.

`infeasible_b2_evidence/` includes each run's original manifest, policy override and route decisions. The three source-hash lists matched byte for byte and are stored in one `team_sources.json`. The batch record gives the Git revision recorded at the start of the local batch, the original VM paths, and the versions and SHA-256 hashes of the client and server iperf3 JSON reports. Both endpoints reported iperf3 3.18 in every run. Directory names identify independent runs across invocations. The third run was launched separately, so its original manifest contains `repetition: 1`.

The following command regenerates the infeasible tables and figure on the VM holding the full raw evidence. Run it from the repository root with the analysis environment active.

```bash
batch="$HOME/topic8-m4-infeasible-qd8LvXgc"
python3 scripts/analyze.py "$batch"/infeasible-B2/run-{01,02,03} \
    --out "$batch/analysis-n3-replay"
```
