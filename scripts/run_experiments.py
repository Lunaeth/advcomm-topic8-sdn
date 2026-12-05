#!/usr/bin/env python3
"""Run the three real workloads, four probes and timed SDN scenarios on the course VM."""

import argparse
import json
import os
import shutil
import subprocess
import sys
import time
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path

from experiment_network import (ROOT, Services, load, request, save, start_network, tables,
                                team_sources, wait_for)


SCENARIOS = {"steady": "steady_baseline", "delay": "delay_degradation_and_recovery",
             "bandwidth": "bandwidth_degradation_variation", "loss": "loss_degradation_variation",
             "infeasible": "infeasible_interactive_rtt"}


def ping_all(net, out, max_attempts=2):
    """Verify all ordered host pairs, retrying once if a single packet hits baseline link loss."""
    failed = 0
    with (out / "pingall.txt").open("x") as log:
        for src in net.hosts:
            for dst in net.hosts:
                if src is dst:
                    continue
                code = 1
                for attempt in range(1, max_attempts + 1):
                    stdout, stderr, code = src.pexec(["ping", "-n", "-c", "1", "-W", "1", dst.IP()])
                    suffix = "" if attempt == 1 else f" (retry {attempt})"
                    log.write(f"{src.name} -> {dst.name}{suffix}: exit={code}\n{stdout}{stderr}\n")
                    if code == 0:
                        break
                if code != 0:
                    failed += 1
                    print(f"Ping failed: {src.name} -> {dst.name} (exit {code}).", flush=True)
    return {"sent": len(net.hosts) * (len(net.hosts) - 1), "failed": failed}


def link_event(team, out, event):
    command = [sys.executable, str(team / "topology/link_control.py"), "--link", event["link_id"],
               "--direction", event["direction"]]
    for key, flag, suffix in (("delay_ms", "--delay", "ms"), ("bw_mbps", "--bw", ""),
                              ("loss_pct", "--loss", "")):
        if key in event:
            command.extend([flag, f"{event[key]:g}{suffix}"])
    response = subprocess.run(command, capture_output=True, text=True, timeout=10)
    with (out / "link_control.log").open("a") as log:
        log.write(" ".join(command) + "\n" + response.stdout + response.stderr + "\n")
    if (response.returncode or "VERIFIED" not in response.stdout
            or "Controller notified (HTTP 200)" not in response.stdout):
        raise RuntimeError(f"Link change or policy notification failed. See {out / 'link_control.log'}.")
    with (team / "results/link_events.jsonl").open() as events:
        return json.loads(events.readlines()[-1])


def route_view(base, folder):
    data = request(base, "/routes")
    source = folder / "controller_snapshot.json"
    snap = load(source) if source.exists() else {}
    return {"mono_ts": time.monotonic(), "policy": data, "confirmed": snap.get("assignments", {}),
            "core_links": len(snap["links"]) if "links" in snap else None,
            "controller_ts": snap.get("mono_ts"), "migration": snap.get("migration")}


def endpoint(services, rule, script, role, label, *args):
    server = role == "server"
    ip = rule["dst_ip" if server else "src_ip"] if services.net is not None else "127.0.0.1"
    host = rule["dst_host" if server else "src_host"]
    common = ["--bind", ip, "--port", str(rule["dst_port"])]
    if not server or script == "sensor_udp.py":
        other = rule["src_ip" if server else "dst_ip"] if services.net is not None else "127.0.0.1"
        common.extend(["--peer", other])
    return services.launch(label, host, script, role, *common, *args)


def collect(args, folder, meta, stack):
    smoke = args.scenario == "smoke"
    if smoke:
        team = ROOT
        for name in ("policies.json", "scenarios.json"):
            shutil.copyfile(ROOT / "config" / name, folder / name)
    else:
        team = team_sources(args.team_refs, stack, folder)
    cfg, policies = load(folder / "scenarios.json"), load(folder / "policies.json")
    case = ({"total_s": args.smoke_seconds, "events": []} if smoke else
            cfg["scenarios"][SCENARIOS[args.scenario]])
    duration = case["total_s"]
    meta["duration_s"] = duration
    if args.scenario == "steady":
        if case["warmup_s"] + case["measure_s"] != duration:
            raise ValueError("The steady warm-up and measurement windows must add to the run duration.")
        meta["warmup_s"] = case["warmup_s"]
    mode = meta["mode"]
    hosts = {c["class_id"]: c for c in policies["classes"]}
    net = base = None
    # Loopback exercises the workload programs. Only a Mininet run can establish which switches forwarded the packets.
    if not smoke:
        net, base = start_network(team, policies, cfg, mode, folder, stack)
        meta["pingall"] = ping_all(net, folder)
        pings = meta["pingall"]
        print(f"Connectivity: {pings['sent'] - pings['failed']}/{pings['sent']} ordered host pairs.", flush=True)
    processes = Services(net, folder, stack)
    probe_dir, bulk_dir, sensor_dir = (folder / name for name in ("probes", "bulk", "sensor"))
    inter = hosts["interactive"]
    h1, h4 = (inter["src_ip"], inter["dst_ip"]) if net is not None else ("127.0.0.1", "127.0.0.1")
    probe_args = ("--run-dir", probe_dir, "--config", folder / "policies.json")
    processes.launch("probe-server", inter["dst_host"], "probes.py", "server", *probe_args,
                     "--bind", h4, "--peer", h1, "--max-seconds", duration + 55)
    processes.ready("probe-server", "READY")
    endpoint(processes, inter, "interactive_udp.py", "server", "interactive-server")
    endpoint(processes, hosts["bulk"], "bulk_iperf.py", "server", "bulk-server",
             "--run-dir", bulk_dir, "--max-seconds", duration + 55)
    endpoint(processes, hosts["sensor"], "sensor_udp.py", "server", "sensor-server",
             "--run-dir", sensor_dir, "--max-seconds", duration + 55)
    # Wait for every receiver before starting the senders so a startup race cannot inflate initial loss.
    for label in ("interactive-server", "bulk-server", "sensor-server"):
        processes.ready(label, "Listening on ")
    if base:
        # Take the reference tables before sending any probes or application traffic.
        tables(net, folder, "before")
        save(folder / "initial_routes.json", route_view(base, folder))
    processes.launch("probe-client", inter["src_host"], "probes.py", "client", *probe_args,
                     "--bind", h1, "--peer", h4, "--duration", duration + 45,
                     *(["--calibrate"] if args.calibrate_probes else []))
    if base:
        processes.launch("probe-relay", None, "probes.py", "relay", *probe_args,
                         "--url", base, "--max-seconds", duration + 55,
                         *(["--full-windows", "--after-calibration"] if args.calibrate_probes else []))
    marker = probe_dir / ("timed-start.json" if args.calibrate_probes else "client-start.json")
    wait_for(marker.is_file, f"Missing {marker.name}. See {folder / 'probe-client.log'}.",
             20 if args.calibrate_probes else 8)
    timing = load(marker)
    probe_start = timing["start_mono_ns"] / 1e9
    first_probe = timing.get("calibration_start_mono_ns", timing["start_mono_ns"]) / 1e9
    time.sleep(max(0, probe_start + 3 - time.monotonic()))
    t0 = time.monotonic()
    meta["probe_lead_s"] = t0 - first_probe
    meta["timed_probe_lead_s"] = t0 - probe_start
    if args.calibrate_probes:
        meta["probe_calibration_s"] = probe_start - first_probe
        print(f"Probe calibration: {meta['probe_calibration_s']:.3f} s. First calibration probe to "
              f"application launch: {meta['probe_lead_s']:.3f} s.", flush=True)
    meta["start_mono_s"] = t0
    # The receiver can keep draining TCP data after the client's sending period.
    # The watchdog covers connection setup, the timed transfer and report exchange.
    bulk_max_seconds = duration + 30
    endpoint(processes, inter, "interactive_udp.py", "client", "interactive-client",
             "--duration", duration, "--log", folder / "interactive.csv")
    endpoint(processes, hosts["bulk"], "bulk_iperf.py", "client", "bulk-client",
             "--duration", duration, "--rate-mbps", hosts["bulk"]["demand_mbps"],
             "--max-seconds", bulk_max_seconds, "--run-dir", bulk_dir)
    # Allow the wrapper to report an iperf3 timeout and reap the child before our own guard.
    bulk_deadline = time.monotonic() + bulk_max_seconds + 5
    endpoint(processes, hosts["sensor"], "sensor_udp.py", "client", "sensor-client",
             "--duration", duration, "--run-dir", sensor_dir)
    meta["client_launch_span_s"] = time.monotonic() - t0
    print(f"Three applications launched for {duration:g} s, {meta['timed_probe_lead_s']:.3f} s after the timed probes.",
          flush=True)
    change_events = list(case.get("events", []))
    if "policy_override" in case:
        change_events.append({"at_s": 10, "override": case["policy_override"]})
    if args.scenario == "steady":
        checkpoints = [case["warmup_s"], case["warmup_s"] + case["measure_s"] / 2]
    else:
        checkpoints = [10, 29, 38, 59, 68] if duration >= 90 else [10]
    next_poll = t0
    previous_link_count = None
    with (folder / "routes.jsonl").open("x", encoding="utf-8") as routes, (folder / "events.jsonl").open("x") as events:
        while (now := time.monotonic()) < t0 + duration:
            elapsed = now - t0
            if change_events and elapsed >= change_events[0]["at_s"]:
                event = change_events.pop(0)
                actual = time.monotonic()
                if "override" in event:
                    override = dict(event["override"])
                    class_id = override.pop("class_id")
                    evidence = request(base, "/policies/" + class_id, override)
                else:
                    evidence = link_event(team, folder, event)
                events.write(json.dumps({"scheduled_s": event["at_s"], "started_s": actual - t0,
                                         "completed_s": time.monotonic() - t0, "input": event,
                                         "evidence": evidence}) + "\n")
                events.flush()
            if base and now >= next_poll:
                view = route_view(base, folder)
                routes.write(json.dumps(view) + "\n")
                routes.flush()
                count = view["core_links"]
                if count != previous_link_count:
                    observed = "unknown" if count is None else count
                    print(f"LLDP at {view['mono_ts'] - t0:.1f} s: {observed}/{len(cfg['core_links'])} "
                          "reciprocal core links.", flush=True)
                    previous_link_count = count
                next_poll += int(max(0, now - next_poll)) + 1
            if base and checkpoints and elapsed >= checkpoints[0]:
                tables(net, folder, f"t{checkpoints.pop(0):g}")
            for label in ("bulk-client", "sensor-client", "probe-client"):
                rc = processes.procs[label].poll()
                if rc not in (None, 0):
                    processes.finish(label, 1)
            time.sleep(min(0.05, max(0, t0 + duration - time.monotonic())))
    if base:
        # Freeze the final routing evidence at the measurement boundary, before TCP drains.
        tables(net, folder, "after")
        final_view = route_view(base, folder)
        save(folder / "final_routes.json", final_view)
        final_count = final_view["core_links"]
        observed = "unknown" if final_count is None else final_count
        print(f"LLDP at measurement end: {observed}/{len(cfg['core_links'])} reciprocal core links.", flush=True)
    processes.finish("interactive-client", 10, allow=(0, 1))
    processes.finish("bulk-client", max(0, bulk_deadline - time.monotonic()))
    for name in ("sensor-client", "bulk-server", "sensor-server"):
        processes.finish(name, 10)
    (probe_dir / "stop.request").touch()
    for name in ("probe-client", "probe-server"):
        processes.finish(name, 7)
    if base:
        processes.finish("probe-relay", 6)
    for script, directory in (("bulk_iperf.py", bulk_dir), ("sensor_udp.py", sensor_dir)):
        subprocess.run([sys.executable, str(ROOT / "workloads" / script),
                        "summarize", "--run-dir", str(directory)], check=True, stdout=subprocess.DEVNULL)
    sensor_start = load(sensor_dir / "summary.json")["start_mono_ns"] / 1e9
    bulk = load(bulk_dir / "summary.json")
    tx_first, tx_last = bulk["sender_start_bounds_s"]
    bulk_start = (tx_first + tx_last) / 2
    totals = [json.loads(row) for row in (folder / "interactive-client.log").read_text().splitlines()
              if row.startswith("{")]
    total = next(row for row in totals if row["event"] == "total")
    save(folder / "interactive_total.json", total)
    inter_start = total["start_mono_ns"] / 1e9
    udp_starts = [sensor_start, inter_start]
    starts = [*udp_starts, bulk_start]
    meta["workload_starts_s"] = {"interactive": inter_start, "bulk": bulk_start, "sensor": sensor_start}
    meta["measured_start_spread_s"] = max(starts) - min(starts)
    meta["bulk_alignment_uncertainty_ms"] = bulk["alignment_uncertainty_ms"]
    meta["bulk_sender_start_bounds_s"] = [tx_first, tx_last]
    meta["bulk_sender_clock_source"] = bulk["sender_clock_source"]
    # Use the h2 sender to check application start times and h5 to align receiver intervals.
    meta["max_start_spread_s"] = max(max(udp_starts + [t]) - min(udp_starts + [t])
                                     for t in (tx_first, tx_last))
    print(f"Application starts from t0: interactive {inter_start - t0:.3f} s, "
          f"bulk [{tx_first - t0:.3f}, {tx_last - t0:.3f}] s, sensor {sensor_start - t0:.3f} s. "
          f"Maximum spread {meta['max_start_spread_s']:.3f} s ({bulk['sender_clock_source']}).", flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--scenario", choices=("smoke", *SCENARIOS), default="smoke")
    parser.add_argument("--mode", choices=("B0", "B1", "B2"), default="B2")
    parser.add_argument("--team-refs", action="store_true",
                        help="Use the fetched Asma, Qingyuan and Andrew branch snapshots in a temporary folder.")
    parser.add_argument("--smoke-seconds", type=int, default=6, help="Loopback traffic duration.")
    parser.add_argument("--calibrate-probes", action="store_true",
                        help="Collect an eight-second calibration before starting the timed probes. "
                             "Use complete forward-loss windows for the policy.")
    parser.add_argument("--repeat", type=int, default=1)
    parser.add_argument("--out", type=Path, help="New evidence directory (new parent for repeated runs).")
    args = parser.parse_args()
    if args.repeat < 1 or args.smoke_seconds < 2:
        parser.error("Choose at least one repetition and at least two smoke-test seconds.")
    if args.scenario != "smoke" and os.geteuid() != 0:
        parser.error("Mininet needs sudo with the project's Python interpreter.")
    if args.scenario == "infeasible" and args.mode != "B2":
        parser.error("The infeasible-policy scenario uses B2.")
    if shutil.which("iperf3") is None:
        parser.error("The bulk workload needs iperf3 on PATH.")
    base = (args.out or ROOT / "results" / "raw" /
            f"{args.scenario}-{args.mode}-{datetime.now():%Y%m%d-%H%M%S-%f}").resolve()
    base.mkdir(parents=True, exist_ok=False)
    for index in range(1, args.repeat + 1):
        out = base if args.repeat == 1 else base / f"run-{index:02}"
        if args.repeat > 1:
            out.mkdir()
        manifest = {"state": "running", "scenario": args.scenario, "repetition": index,
                    "mode": "LOCAL" if args.scenario == "smoke" else args.mode}
        print(f"Evidence: {out}", flush=True)
        save(out / "manifest.json", manifest)
        try:
            with ExitStack() as stack:
                collect(args, out, manifest, stack)
            manifest["state"] = "collected"
        except BaseException as error:
            manifest.update(state="failed", error=str(error) or type(error).__name__)
            raise
        finally:
            save(out / "manifest.json", manifest)
        print(f"COLLECTED: {args.scenario}, {manifest['mode']}; {out}", flush=True)
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "analyze.py"), str(base),
                           "--out", str(base / "analysis"), "--no-plots"]).returncode


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ImportError, OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
        sys.exit(f"Experiment failed: {error}")
