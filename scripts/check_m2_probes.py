#!/usr/bin/env python3
"""Verify each UDP path using OpenFlow packet counts, host receipts and REST readback."""

import argparse
import csv
import json
import math
import os
import re
import subprocess
import sys
import time
from collections import Counter
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

from experiment_network import ROOT, Services, load, request, save, start_network, tables, team_sources


def flow_counters(path, sender, receiver):
    """Read the packet count for each probe port, cookie and direction on each switch."""
    switches = {}
    counts = None
    directions = (("forward", sender, receiver, "dst"), ("reverse", receiver, sender, "src"))
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.startswith("=== "):
            counts = switches.setdefault(line.split()[1], Counter())
            continue
        if counts is None or not re.search(r"\budp\b", line):
            continue
        fields = dict(re.findall(r"\b(\w+)=([^,\s]+)", line))
        for direction, src, dst, port_field in directions:
            if fields.get("nw_src") != src or fields.get("nw_dst") != dst:
                continue
            port = fields.get("tp_" + port_field, fields.get("udp_" + port_field))
            if port is not None:
                key = (int(fields["cookie"], 0), int(port), direction)
                counts[key] += int(fields["n_packets"])
    return switches


def json_lines(path):
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


def evaluate(folder, policies, config, interactive, after_path):
    probes = folder / "probes"
    finished = load(probes / "finished.json")
    start = finished["start_mono_ns"] / 1e9
    duration = (finished["end_mono_ns"] - finished["start_mono_ns"]) / 1e9
    before, after = (flow_counters(p, interactive["src_ip"], interactive["dst_ip"])
                     for p in (folder / "flows-before.txt", after_path))
    switches = {int(sw["dpid"], 16): sw["name"] for sw in config["switches"]}
    if set(before) != set(switches.values()) or set(after) != set(switches.values()):
        raise ValueError("A switch is missing from the before or after flow-table evidence.")
    reports = json_lines(probes / "windows.jsonl")
    # Match each accepted POST to its branch and sample time so another successful update cannot validate this window.
    accepted = {(p["branch_id"], p["mono_ts"]) for p in json_lines(probes / "posts.jsonl")
                if p.get("status") == 200 and p.get("accepted") is True}
    controller = load(folder / "topology-after-probes.json")["branches"]
    outcome = {}
    for name, spec in policies["probe_branches"].items():
        path = [switches[n] for n in spec["nodes"]]
        deltas = {}
        for sw in switches.values():
            deltas[sw] = {}
            for direction in ("forward", "reverse"):
                key = (int(spec["cookie"], 0), spec["udp_port"], direction)
                deltas[sw][direction] = after[sw][key] - before[sw][key]
        off_path = all(all(n == 0 for n in pair.values()) for sw, pair in deltas.items() if sw not in path)
        with (probes / f"probes_{name}.csv").open(encoding="utf-8", newline="") as stream:
            packets = list(csv.DictReader(stream))
        echoes = sum(row["lost"] == "0" for row in packets)
        arrivals = sum(row["forward_lost"] == "0" for row in packets)
        # Every confirmed h4 arrival traversed the forward rules. Every echo seen at h1
        # also traversed the reverse rules. Earlier hops may count packets later lost.
        on_path = all(deltas[sw]["forward"] >= max(1, arrivals) and
                      deltas[sw]["reverse"] >= max(1, echoes) for sw in path)
        pps = len(packets) / duration
        branch_reports = [row for row in reports if row["branch_id"] == name]
        received = controller.get(name, {})
        # Match the API's retained timestamp to a specific acknowledged measurement window.
        window = next((row for row in reversed(branch_reports)
                       if (name, row["mono_ts"]) in accepted and row["mono_ts"] == received.get("mono_ts")), None)
        fresh_metrics = bool(window and received.get("up") and received.get("stale") is False
                             and received.get("nodes") == spec["nodes"] and window["nodes"] == spec["nodes"]
                             and window["forward_window_end_s"] is not None
                             and window["forward_window_end_s"] - start >= 5 and window["forward_samples"] > 0
                             and received.get("samples") == window["samples"] > 0
                             and all(received.get(key) is not None and window.get(key) is not None
                                     and math.isclose(received[key], window[key], rel_tol=0, abs_tol=0.00051)
                                     for key in ("p95_rtt_ms", "loss_pct")))
        checks = {"expected_switches_both_directions": on_path, "no_other_switch_counted": off_path,
                  "h4_capture_and_h1_echo": finished["h4_complete"] and 0 < echoes <= len(packets) and arrivals > 0,
                  "probe_rate_50_to_100_pps": 50 <= pps <= 100 + 1 / duration,
                  "controller_has_measured_window": fresh_metrics}
        outcome[name] = {
            "path": path, "udp_port": spec["udp_port"], "cookie": spec["cookie"], "counter_deltas": deltas,
            "sent": len(packets), "echoes": echoes, "seen_at_h4": arrivals, "actual_pps": round(pps, 2),
            "accepted_windows": sum((name, r["mono_ts"]) in accepted for r in branch_reports),
            "total_windows": len(branch_reports), "window": window, "checks": checks, "passed": all(checks.values()),
        }
    return outcome


def run(args, folder):
    with ExitStack() as stack:
        team = team_sources(args.team_refs, stack, folder)
        policies, config = (load(folder / n) for n in ("policies.json", "scenarios.json"))
        branches = policies["probe_branches"]
        if set(branches) != {"P1", "P2", "P3", "P4"} or len({b["udp_port"] for b in branches.values()}) != 4:
            raise ValueError("The configured probe paths must have four distinct UDP ports for P1 through P4.")
        interactive = {c["class_id"]: c for c in policies["classes"]}["interactive"]
        print("Starting the project controller and waiting for six switches and eight core links.", flush=True)
        net, base = start_network(team, policies, config, "B2", folder, stack)
        services = Services(net, folder, stack)
        common = ("--run-dir", folder / "probes", "--config", folder / "policies.json")
        src, dst = interactive["src_ip"], interactive["dst_ip"]
        services.launch("probe-server", interactive["dst_host"], "probes.py", "server", *common,
                        "--bind", dst, "--peer", src, "--max-seconds", args.duration + 30)
        services.ready("probe-server", "READY")
        tables(net, folder, "before")
        print(f"Sending 64-byte probes on all four paths for {args.duration} seconds.", flush=True)
        services.launch("probe-client", interactive["src_host"], "probes.py", "client", *common,
                        "--bind", src, "--peer", dst, "--duration", args.duration)
        services.launch("probe-relay", None, "probes.py", "relay", *common, "--url", base,
                        "--max-seconds", args.duration + 15)
        services.finish("probe-client", args.duration + 8)
        services.finish("probe-server", 5)
        services.finish("probe-relay", 6)
        save(folder / "topology-after-probes.json", request(base, "/topology"))
        for index in range(4):
            label = f"end-{index + 1}"
            tables(net, folder, label)
            snapshot = folder / f"flows-{label}.txt"
            outcome = evaluate(folder, policies, config, interactive, snapshot)
            if all(row["checks"]["expected_switches_both_directions"] for row in outcome.values()) or index == 3:
                snapshot.rename(folder / "flows-after.txt")
                break
            # OVS can take another statistics refresh to account for the final packets.
            time.sleep(1)
    passed = sum(row["passed"] for row in outcome.values())
    save(folder / "check.json", {"setup": "Mininet, six OpenFlow 1.3 switches, live B2 policy",
                                 "branches": outcome, "passed": passed == len(outcome)})
    for name, row in outcome.items():
        window = row["window"] or {}
        rtt, loss = window.get("p95_rtt_ms"), window.get("loss_pct")
        metrics = f"p95 {rtt:.2f} ms, forward loss {loss:.2f}%" if rtt is not None and loss is not None else "no confirmed window"
        middle = row["path"][1]
        count = row["counter_deltas"][middle]
        print(f"{name} [{'OK' if row['passed'] else 'CHECK'}] UDP/{row['udp_port']}, "
              f"{middle} forward/reverse {count['forward']}/{count['reverse']}, {metrics}, "
              f"API {row['accepted_windows']}/{row['total_windows']} windows")
        if not row["passed"]:
            print("  Check: " + ", ".join(k for k, ok in row["checks"].items() if not ok))
    print(f"{'PASS' if passed == 4 else 'CHECK'}: {passed}/4 probe paths verified. Evidence: {folder}")
    return 0 if passed == 4 else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--team-refs", action="store_true", help="Use the already-fetched feature branches.")
    parser.add_argument("--duration", type=int, default=10, help="Probe time in seconds (default 10).")
    parser.add_argument("--out", type=Path, help="New directory for this run's evidence.")
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("Use sudo with the project Python interpreter to start Mininet.")
    if args.duration < 6:
        parser.error("--duration must be at least six seconds to observe a full loss window")
    folder = (args.out or ROOT / "results/raw" / f"m2-probes-{datetime.now():%Y%m%d-%H%M%S-%f}").resolve()
    folder.mkdir(parents=True, exist_ok=False)
    print(f"Evidence: {folder}", flush=True)
    return run(args, folder)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ImportError, OSError, KeyError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f"Probe check failed: {error}")
