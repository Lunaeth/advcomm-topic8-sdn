"""Evaluate topology, forwarding and measured application criteria from saved run evidence."""

import json
import re
from collections import defaultdict


def read(path):
    return json.loads(path.read_text())


def flow_counts(path, required_switches=()):
    switch = None
    counts = defaultdict(int)
    seen = set()
    for line in path.read_text().splitlines():
        if line.startswith("=== "):
            switch = line.split()[1]
            seen.add(switch)
            continue
        cookie = re.search(r"\bcookie=(0x[0-9a-fA-F]+)", line)
        packets = re.search(r"\bn_packets=(\d+)", line)
        if switch and cookie and packets:
            counts[switch, int(cookie[1], 16)] += int(packets[1])
    missing = set(required_switches) - seen
    if missing:
        raise ValueError(f"{path.name} is missing switch sections: {', '.join(sorted(missing))}.")
    return counts


def static_forwarding(run, policy, expected):
    branches = policy["probe_branches"]
    switches = {f"s{n}" for spec in branches.values() for n in spec["nodes"]}
    if run.case == "steady":
        start = run.manifest.get("warmup_s", 10)
        middle = (start + run.duration) / 2
        labels = (f"t{start:g}", f"t{middle:g}", "after")
    else:
        labels = ("before", "after")
    snapshots = [flow_counts(run.path / f"flows-{label}.txt", switches) for label in labels]
    tests = {r["class_id"]: (int(r["cookie"], 16), expected[r["class_id"]]) for r in policy["classes"]}
    tests.update({f"probe-{b}": (int(spec["cookie"], 16), b) for b, spec in branches.items()})
    result = {}
    for label, (cookie, branch) in tests.items():
        segments = []
        for i, (before, end) in enumerate(zip(snapshots, snapshots[1:])):
            deltas = {}
            for candidate, spec in branches.items():
                transit = f"s{spec['nodes'][1]}"
                deltas[candidate] = end[transit, cookie] - before[transit, cookie]
            ok = deltas[branch] > 0 and all(d == 0 for b, d in deltas.items() if b != branch)
            segments.append({"from": labels[i], "to": labels[i + 1], "transit_packet_deltas": deltas, "passed": ok})
        result[label] = {"expected": branch, "segments": segments, "passed": all(s["passed"] for s in segments)}
    return result


def between(value, lower, upper):
    return value is not None and lower <= value <= upper


def assignment_matches(record, expected, branches):
    classes = record["policy"]["classes"]
    return (record["confirmed"] == expected
            and all(classes[c]["branch_id"] == b and classes[c]["path"] == branches[b]["nodes"]
                    for c, b in expected.items()))


def topology_matches(topo, scenario):
    """Compare the live core links and host attachment points with the frozen port map."""
    dpids = {s["name"]: int(s["dpid"], 16) for s in scenario["switches"]}
    expected_hosts = {h["ip"].split("/")[0]: (h["name"], dpids[h["switch"]], h["switch_port"])
                      for h in scenario["hosts"]}
    observed_hosts = {ip: (h["host"], h["dpid"], h["port"]) for ip, h in topo["hosts"].items()}
    expected_edges = {frozenset(((dpids[e["u"]], e["u_port"]), (dpids[e["v"]], e["v_port"])))
                      for e in scenario["core_links"]}
    observed_edges = {frozenset(((e["u"], e["u_port"]), (e["v"], e["v_port"])))
                      for e in topo["links"] if e["up"]}
    return (len(dpids) == len(expected_hosts) == 6 and len(expected_edges) == 8
            and set(topo["switches"]) == set(dpids.values()) and observed_hosts == expected_hosts
            and observed_edges == expected_edges and len(topo["mininet_data_links"]) == 14)


def evaluate(run, trials):
    if run.case == "smoke":
        ok = all(r["goodput_mbps"] is not None and r["goodput_mbps"] > 0 for r in trials)
        return {"verdict": "LOCAL WORKLOADS PASS" if ok else "CHECK LOCAL WORKLOADS",
                "received_by_all_three_apps": ok}
    meta = run.manifest
    cfg = read(run.path / "policies.json")
    topo = read(run.path / "s1_setup_topology.json")
    # The verdict combines the gates for this scenario. Per-window service targets are reported below for comparison.
    gates = {
        "six_switches_six_hosts_fourteen_links": topology_matches(topo, read(run.path / "scenarios.json")),
        "ping_all_30": meta["pingall"] == {"sent": 30, "failed": 0},
        "three_starts_within_one_second": meta.get("max_start_spread_s", meta["measured_start_spread_s"]
                                                   + meta["bulk_alignment_uncertainty_ms"] / 1000) <= 1,
    }
    details = {}
    specs = {c["class_id"]: c for c in cfg["classes"]}
    expected = {"interactive": "P1", "bulk": "P2", "sensor": "P3"}
    if run.mode == "B0":
        expected = dict.fromkeys(expected, "P1")
    first = next((r for r in run.routes if set(r["confirmed"]) == set(expected)
                  and all(r["policy"]["classes"][c]["path"] for c in expected)), None)
    details["first_complete_assignment"] = first["confirmed"] if first else {}
    gates["initial_confirmed_assignments"] = bool(first and assignment_matches(first, expected, cfg["probe_branches"]))
    targets = []
    for row in trials:
        c = specs[row["class_id"]]
        targets.append({"window": row["window"], "class_id": row["class_id"],
                        "goodput": between(row["goodput_mbps"], c["min_goodput_mbps"], float("inf")),
                        "loss": between(row["loss_pct"], 0, c["max_loss_pct"]),
                        "rtt": between(row["p95_rtt_ms"], 0, c["max_p95_rtt_ms"])})
    if run.case == "steady":
        steady_start = meta.get("warmup_s", 10)
        steady_routes = [r for r in run.routes if steady_start <= r["mono_ts"] - run.origin < run.duration]
        gates["steady_confirmed_assignments"] = bool(steady_routes) and all(
            assignment_matches(r, expected, cfg["probe_branches"]) for r in steady_routes)
        details["confirmed_during_measurement"] = {
            c: sorted({r["confirmed"].get(c) or "unassigned" for r in steady_routes}) for c in expected
        }
        gates["all_classes_report_goodput_loss_and_rtt"] = all(
            row["goodput_mbps"] is not None and row["loss_samples"] > 0 and row["loss_pct"] is not None
            and row["rtt_samples"] > 0 and row["p95_rtt_ms"] is not None for row in trials)
        reports = [json.loads(line) for line in (run.path / "probes/posts.jsonl").read_text().splitlines()]
        details["probe_reports_accepted"] = {branch: sum(
            r["branch_id"] == branch and r.get("status") == 200 and r.get("accepted") is True
            and steady_start <= r["mono_ts"] - run.origin < run.duration for r in reports)
            for branch in cfg["probe_branches"]}
        gates["all_four_probes_report_during_measurement"] = all(details["probe_reports_accepted"].values())
        details["forwarding"] = static_forwarding(run, cfg, expected)
        gates["measured_transit_counters"] = all(row["passed"] for row in details["forwarding"].values())
        # B0 shares P1 by design. Congestion there is a baseline result, so the three service thresholds gate B1 and B2 only.
        if run.mode != "B0":
            core = {r["class_id"]: r for r in targets}
            gates["interactive_p95_bulk_goodput_sensor_loss"] = (
                core["interactive"]["rtt"] and core["bulk"]["goodput"] and core["sensor"]["loss"])
    else:
        events = [json.loads(line) for line in (run.path / "events.jsonl").read_text().splitlines()]
        traces = [(record["mono_ts"] - run.origin, record) for record in run.routes]
        if run.case == "infeasible":
            override_at = events[0]["completed_s"] if len(events) == 1 else float("inf")
            after = [r["policy"]["classes"] for t, r in traces if t >= override_at + 1]
            gates["recorded_5_ms_override"] = len(events) == 1 and events[0]["input"]["override"].get("max_p95_rtt_ms") == 5
            gates["explicit_interactive_degraded"] = any(
                r["interactive"]["status"] == "DEGRADED" and "rtt" in
                json.dumps(r["interactive"].get("unmet_constraints", [])).lower() for r in after)
            other = [r for r in trials if r["class_id"] in ("bulk", "sensor") and r["window"] == "override"]
            gates["other_applications_still_deliver"] = len(other) == 2 and all(
                r["goodput_mbps"] is not None and r["goodput_mbps"] > 0 for r in other)
        else:
            gates["two_verified_link_events"] = (len(events) == 2
                and [e["scheduled_s"] for e in events] == [30, 60]
                and all("mono_ts" in e["evidence"] for e in events))
            if run.mode in ("B0", "B1"):
                gates["reference_assignments_remained_fixed"] = bool(first) and all(
                    r["confirmed"] == expected for _, r in traces if r["mono_ts"] >= first["mono_ts"])
                details["forwarding"] = static_forwarding(run, cfg, expected)
                gates["measured_transit_counters"] = all(r["passed"] for r in details["forwarding"].values())
            elif run.case == "delay" and gates["two_verified_link_events"]:
                changed = events[0]["evidence"]["mono_ts"] - run.origin
                restored = events[1]["evidence"]["mono_ts"] - run.origin
                # Use the first confirmed route after injection; a policy request alone cannot establish when forwarding changed.
                moved = next((t for t, r in traces if changed <= t < restored
                              and r["confirmed"].get("interactive") == "P4"), None)
                details["first_observed_P4_after_injection_s"] = None if moved is None else moved - changed
                before_change = [r for t, r in traces if t < changed]
                gates["interactive_on_P1_before_injection"] = bool(before_change) and (
                    before_change[-1]["confirmed"].get("interactive") == "P1")
                gates["observed_P4_within_5_s"] = moved is not None and moved - changed <= 5
                old = flow_counts(run.path / "flows-t38.txt")
                later = flow_counts(run.path / "flows-t59.txt")
                cookie = int(specs["interactive"]["cookie"], 16)
                dp = f"s{cfg['probe_branches']['P4']['nodes'][1]}"
                details["interactive_P4_packets_38_to_59_s"] = later[dp, cookie] - old[dp, cookie]
                gates["P4_forwarded_interactive_packets"] = details["interactive_P4_packets_38_to_59_s"] > 0
                gates["bulk_and_sensor_remained_on_P2_P3"] = all(r["confirmed"].get("bulk") == "P2"
                    and r["confirmed"].get("sensor") == "P3" for t, r in traces if t >= changed)
                recovery = [r["confirmed"].get("interactive") for t, r in traces if t >= restored]
                flips = sum(a != b for a, b in zip(recovery, recovery[1:]))
                details["observed_recovery_changes"] = flips
                gates["no_recovery_oscillation"] = bool(recovery) and flips <= 1
                gates["degraded_and_recovery_rtt"] = all(x["rtt"] for x in targets if x["class_id"] == "interactive"
                                                        and x["window"] in ("degraded_link", "recovery"))
            elif run.mode == "B2" and gates["two_verified_link_events"]:
                # For both instructor variants, record whether the affected class left the degraded path.
                affected = "bulk" if run.case == "bandwidth" else "sensor"
                changed, restored = [e["evidence"]["mono_ts"] - run.origin for e in events]
                gates["affected_traffic_moved"] = any(
                    r["confirmed"].get(affected) not in (None, expected[affected])
                    for t, r in traces if changed <= t < restored)
    return {"verdict": "PASS" if all(gates.values()) else "CHECK", "gates": gates,
            "service_targets_by_window": targets, **details}
