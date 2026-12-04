# M4 OpenFlow evidence

## December 4 integrated delay trials

The integrated runner launched three applications and four pinned UDP probes on six Open vSwitch switches under Ubuntu 24.04.5. Each run lasted 90 s. At about 30 s it raised both directions of s1–s2 from 2 to 20 ms. At about 60 s it restored 2 ms. Times below use the actual verified readback as their origin. The per-run Interactive p95 RTT limit was 38 ms. The measured revision was `f0f6428` in a freshly provisioned local VM. [Source verification](provenance.txt) · [Environment and file hashes](environment-and-source-hashes.txt) · [Guest versions](guest-environment.txt) · [Unit tests](unit-tests.txt)

**Two of the three B2 trials met every scenario check.** The policy requested P4 for Interactive in trials 1 and 3 and P3 in trial 2. OpenFlow confirmed the requested route in all three cases. All runs reached 30 of 30 ordered host pairs under the runner's retry rule.

| Trial | Confirmed route | P1 probe p95 before → first violation | Readback → probe | Probe → decision | Decision → ingress confirmation | Readback → ingress confirmation | Readback → cleanup complete | Runner's first sampled P4 | Scenario result |
|---|---|---:|---:|---:|---:|---:|---:|---:|---|
| 1 | P1 → P4 | 14.95 → 50.57 ms | 0.785 s | 1.142 s | 8.58 ms | 1.936 s | 3.010 s | 3.810 s | PASS |
| 2 | P1 → P3 | 18.07 → 49.99 ms | 0.782 s | 1.138 s | 10.70 ms | 1.931 s | 3.007 s | Unobserved | CHECK |
| 3 | P1 → P4 | 15.07 → 49.53 ms | 0.816 s | 1.181 s | 6.32 ms | 2.003 s | 3.053 s | 3.851 s | PASS |

In trial 1, the Interactive cookie on s2 had 13,824 forward packets and 13,821 reverse packets at t29. At t38 its two rules were on s5, with 2,701 and 2,707 packets. By t59 those s5 counts had grown to 13,045 and 13,049, a combined gain of 20,686. At s5 port 2, the controller measured 103 packets transmitted over its 1.011 s interval before degradation and 592 over its 1.010 s interval at t38. Direct OVS reads counted 12,536 outgoing packets on that port between t38 and t59. The port totals include all traffic on that interface. The cookie counts isolate Interactive in both directions.

Trial 2 diverged before the planned delay injection. The policy moved Bulk from P2 to P4 when the P2 probe reached 164.679 ms RTT and 1.333% loss against the Bulk limits of 120 ms and 1%. After the s1–s2 change, the policy moved Interactive to P3 and Sensor to P2. The controller confirmed the Interactive move in 1.931 s. The trial missed the expected P4 move, P4 Interactive packet gain and isolation of Bulk and Sensor. The runner observed zero Interactive branch changes in the recovery window.

In trial 3, s5's Interactive rules gained 20,775 packets from t38 to t59. After restoration, the first acknowledged P1 probe window within 38 ms appeared after 2.798 s, 2.652 s and 2.840 s in trials 1–3 respectively. Interactive remained on P4, P3 and P4 through the final observed recovery samples. The runner recorded zero Interactive branch changes after restoration in all three trials.

## Reading the records

| File | Measurement |
|---|---|
| [Convergence](convergence.csv) | One row per verified change. Each row identifies the affected application, its branch before the change, and its last observed branch in that window. |
| [Flow tables](flow-rules.csv) | Each row describes one directional application or probe rule observed on transit switch s2, s3, s4 or s5. It retains the cookie, addresses, service port, input/output ports, cumulative packet/byte counts and rule age from `ovs-ofctl`. |
| [Port counters](port-deltas.csv) | One row per transit port per checkpoint. The `delta_*` columns cover one actual controller polling interval. The `ovs_delta_*` columns compare direct OVS reads at consecutive checkpoints. Both sets include concurrent applications, branch probes and control traffic. |
| [Run index](run-index.json) | Run status, SHA-256 hashes of raw inputs, checkpoint availability, and each controller path transaction with its phase timestamps. |
| [Selected raw inputs](selected-inputs.zip) | Byte-for-byte copies of the indexed inputs, grouped by run. Extract this archive into a fresh directory to regenerate the CSVs. |

All timestamps come from monotonic clocks on the same VM within a run. The runner's checkpoint labels are scheduled times. A flow table is a sequential read across six switches. The qdisc timestamp follows those reads. Each direct OVS port dump has its own start and end. A blank numeric cell denotes unavailable evidence.

Of 168 transit-port checkpoint rows, 160 have controller one-poll byte deltas. All eight rows at the initial `before` checkpoint of trial 2 lack an eligible interval. The subsequent checkpoints cover the period around the link change in each trial.

### Convergence

1. **Change applied.** The link script records `readback_mono_s` after verifying the requested Linux traffic-control settings in both directions. The successful HTTP 200 arrives by `notify_http200_by_mono_s`. Its precise receipt time is not recorded.
2. **Probe detection.** The extractor pairs a branch window from `probes/windows.jsonl` with its HTTP 200 acknowledgement in `probes/posts.jsonl` by branch ID and window timestamp. It records the first acknowledged window above the per-run limit after degradation, or within the limit after restoration. The timestamp is when the probe summarized its rolling measurements. It does not identify a single packet or a policy callback. A pre-change sample within 2.5 s provides the comparison.
3. **Decision.** The policy JSONL records the evaluation timestamp, old and new path, observed metric and reason. The extractor reports the first matching decision for the affected class in the event window. A restored link can leave the class on its current branch. When a class had already left the affected branch, or the metric had already crossed the threshold, the CSV preserves those observations.
4. **Forwarding confirmation.** Each matching controller transaction has a stage barrier for the downstream rules and an ingress barrier for both directions. The controller waits at least one second before deleting obsolete rules and confirming cleanup. `readback_to_ingress_ms` and `readback_to_complete_ms` require the ordered sequence shown in `sequence_evidence`. The two durations describe forwarding change and transaction completion respectively. `decision_to_ingress_ms` measures the controller path independently of probe attribution.

The diagnostic ICMP rule uses cookie `0x11`. Application rules use `0x31` for Interactive, `0x32` for Bulk and `0x33` for Sensor. The four pinned probe cookies are `0x21`–`0x24`. The flow CSV retains application and probe rules. On the fixed topology, P1 crosses s2, P2 crosses s3, P3 crosses s4 and P4 crosses s5. A newly installed rule starts its counters at zero. For that reason the CSV reports counters for each rule instance alongside its age.

### Earlier trial series

Fuyuan's December 3 delay trials used an Interactive p95 RTT limit of 30 ms. The December 4 merged configuration uses 38 ms. In the older series, trial 1 first showed Interactive on P3 4.740 s after the delay readback. Trial 2 was already on P3 before that change. Trial 3 first showed P4 after 3.680 s, with its Interactive flow on s5 at t38 and on s4 at t59. Those times come from periodic assignment samples. Only measurements taken with the merged configuration are included in the December 4 timing table. [Earlier trial checks](../../fuyuan-m3-xqla5xpj/delay/checks.json) · [Earlier decision and limit](../../fuyuan-m3-xqla5xpj/delay/run-03/route_decisions.jsonl) · [Trial 3 sampled assignments](../../fuyuan-m3-xqla5xpj/delay/run-03/confirmed_routes.csv) · [Flows at t38](../../fuyuan-m3-xqla5xpj/delay/run-03/flows-t38.txt) · [Flows at t59](../../fuyuan-m3-xqla5xpj/delay/run-03/flows-t59.txt) · [Merged policy](../../../config/policies.json)

### Reproduce

From the integrated checkout in the project Linux environment, use a fresh output directory. In the first terminal, start the recorder before the trial. The path may be absent at startup. It should be a new path for each series.

```sh
sudo python3 scripts/observe_controller.py /tmp/qingyuan-delay-trials
```

In the second terminal, activate the project virtual environment. Run each trial separately so its own folder contains the scenario checks as in the recorded series. The runner saves the link readbacks, probe windows, decisions, controller log and six-switch flow tables. The recorder adds transit-port snapshots. Stop the recorder after the last run.

```sh
for trial in run-01 run-02 run-03; do
    sudo "$(command -v python3)" scripts/run_experiments.py --mode B2 --scenario delay \
        --calibrate-probes --out "/tmp/qingyuan-delay-trials/$trial"
done
python3 scripts/summarize_controller_run.py /tmp/qingyuan-delay-trials \
    --out /tmp/qingyuan-delay-report --archive
```

The runner can return a nonzero status after collecting measurements when a scenario check fails. The extractor preserves collected runs and lists runs that failed early in the index. To audit a numeric result, use its run name, source filename, cookie and timestamp. Compare the raw file SHA-256 with its entry in the index.
