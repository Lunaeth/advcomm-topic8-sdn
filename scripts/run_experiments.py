#!/usr/bin/env python3
"""Run the three real workloads, four probes and timed SDN scenarios on the course VM."""

# Parse the scenario, routing mode and repetition count supplied on the command line.
import argparse
# Encode event and route records as JSON and decode workload summaries.
import json
# Check the effective user ID before starting a privileged Mininet run.
import os
# Copy the run configuration and locate iperf3 on the executable search path.
import shutil
# Invoke the link-control tool, workload summarizers and final analysis in separate processes.
import subprocess
# Reuse the active Python interpreter for children and return the experiment status to the shell.
import sys
# Use a monotonic clock for schedules and elapsed times, independent of wall-clock adjustments.
import time
# Register network and process cleanup as resources are started during each run.
from contextlib import ExitStack
# Stamp automatically named output directories with the local date and time.
from datetime import datetime
# Build filesystem paths for configuration, raw measurements and analysis output.
from pathlib import Path

# Import the shared process, JSON, REST and network helpers used throughout a run.
from experiment_network import (ROOT, Services, ensure_venv_python, load, request, save,
                                # Include network launch, table snapshots, team sources and wait helpers.
                                start_network, tables, team_sources, wait_for)


# Map the short steady and delay CLI names to entries in scenarios.json.
SCENARIOS = {"steady": "steady_baseline", "delay": "delay_degradation_and_recovery",
             # Resolve the bandwidth and loss variations to their configured sequences of link changes.
             "bandwidth": "bandwidth_degradation_variation", "loss": "loss_degradation_variation",
             # Select the interactive RTT override for the infeasible-policy scenario.
             "infeasible": "infeasible_interactive_rtt"}


# Test each direction between distinct hosts and return reachability counts.
def ping_all(net, out, max_attempts=2):
    """Verify all ordered host pairs, retrying once if a single packet hits baseline link loss."""
    # Count host pairs that exhaust their attempts without a successful ping.
    failed = 0
    # Create a fresh evidence file that retains every attempt, including failures followed by a retry.
    with (out / "pingall.txt").open("x") as log:
        # Choose the host namespace from which to send the echo request.
        for src in net.hosts:
            # Try every host as a destination for this source.
            for dst in net.hosts:
                # Exclude the source host itself from the reachability matrix.
                if src is dst:
                    # Advance to the next destination without recording a self-ping.
                    continue
                # Treat the pair as unsuccessful until a ping returns its exit status.
                code = 1
                # Give each ordered pair up to the specified number of attempts.
                for attempt in range(1, max_attempts + 1):
                    # Send one numeric-address ping from the source host and allow one second for a reply.
                    stdout, stderr, code = src.pexec(["ping", "-n", "-c", "1", "-W", "1", dst.IP()])
                    # Mark later attempts so the first probe and its retries can be distinguished in the log.
                    suffix = "" if attempt == 1 else f" (retry {attempt})"
                    # Save both output streams and the exit code alongside the source and destination.
                    log.write(f"{src.name} -> {dst.name}{suffix}: exit={code}\n{stdout}{stderr}\n")
                    # A zero ping exit status establishes reachability for this ordered pair.
                    if code == 0:
                        # Move on as soon as a reply succeeds to avoid testing the same pair again.
                        break
                # Check the last attempt after the retry loop has ended.
                if code != 0:
                    # Count a failure once per ordered pair, regardless of how many packets were tried.
                    failed += 1
                    # Identify any still-unreachable direction in the live terminal output.
                    print(f"Ping failed: {src.name} -> {dst.name} (exit {code}).", flush=True)
    # Report how many distinct directions were tested and how many remained unreachable.
    return {"sent": len(net.hosts) * (len(net.hosts) - 1), "failed": failed}


# Apply one scheduled link change through the project's topology tool and collect its evidence.
def link_event(team, out, event):
    # Build the tool invocation using this Python environment and the chosen link ID.
    command = [sys.executable, str(team / "topology/link_control.py"), "--link", event["link_id"],
               # Use the event's configured direction to select the affected end or ends of the link.
               "--direction", event["direction"]]
    # Map the delay and bandwidth configuration fields to their command-line flags and units.
    for key, flag, suffix in (("delay_ms", "--delay", "ms"), ("bw_mbps", "--bw", ""),
                              # Include the loss percentage among the parameters that a scenario can alter.
                              ("loss_pct", "--loss", "")):
        # Only pass a traffic-control setting when this event specifies it.
        if key in event:
            # Format the value for the topology tool, adding the millisecond unit for delay.
            command.extend([flag, f"{event[key]:g}{suffix}"])
    # Bound the tool's run time and retain both output streams for diagnosis.
    response = subprocess.run(command, capture_output=True, text=True, timeout=10)
    # Append to one log so degradation and restoration remain in chronological order.
    with (out / "link_control.log").open("a") as log:
        # Save the exact command and its response in the run's evidence folder.
        log.write(" ".join(command) + "\n" + response.stdout + response.stderr + "\n")
    # Require a successful process exit and confirmation that the kernel settings were read back.
    if (response.returncode or "VERIFIED" not in response.stdout
            # Also require an HTTP acknowledgement from the policy service.
            or "Controller notified (HTTP 200)" not in response.stdout):
        # Stop collection if either the link setting or notification could not be verified.
        raise RuntimeError(f"Link change or policy notification failed. See {out / 'link_control.log'}.")
    # Open the detailed event history written by the topology tool after the successful update.
    with (team / "results/link_events.jsonl").open() as events:
        # Return the newest readback record for inclusion in this run's event timeline.
        return json.loads(events.readlines()[-1])


# Take one observation pairing the policy response with a forwarding-controller snapshot.
def route_view(base, folder):
    # Fetch the latest policy routing view from the REST service.
    data = request(base, "/routes")
    # Locate the snapshot the forwarding controller writes in the current run directory.
    source = folder / "controller_snapshot.json"
    # Allow early polling before the controller has published its first snapshot.
    snap = load(source) if source.exists() else {}
    # Timestamp the observation and retain both the policy's view and confirmed class assignments.
    return {"mono_ts": time.monotonic(), "policy": data, "confirmed": snap.get("assignments", {}),
            # Record the number of discovered core links when the snapshot contains a link list.
            "core_links": len(snap["links"]) if "links" in snap else None,
            # Preserve the controller's own timestamp and migration state alongside the poll time.
            "controller_ts": snap.get("mono_ts"), "migration": snap.get("migration")}


# Build the common network arguments for one application client or server.
def endpoint(services, rule, script, role, label, *args):
    # Determine whether to use the receiving or sending side of the class definition.
    server = role == "server"
    # Bind to the selected class address in Mininet or use loopback for a smoke test.
    ip = rule["dst_ip" if server else "src_ip"] if services.net is not None else "127.0.0.1"
    # Select the Mininet host assigned to this endpoint's role.
    host = rule["dst_host" if server else "src_host"]
    # Pass the local bind address and the class's service port to the workload.
    common = ["--bind", ip, "--port", str(rule["dst_port"])]
    # Clients need a destination, and the sensor server also needs the expected sender address.
    if not server or script == "sensor_udp.py":
        # Choose the opposite endpoint's IP, falling back to loopback in local tests.
        other = rule["src_ip" if server else "dst_ip"] if services.net is not None else "127.0.0.1"
        # Add the peer address using the workload scripts' shared option name.
        common.extend(["--peer", other])
    # Launch the endpoint with its common options and any workload-specific arguments.
    return services.launch(label, host, script, role, *common, *args)


# Collect one run into its own evidence directory using the caller's cleanup stack.
def collect(args, folder, meta, stack):
    # Identify the loopback workload test, which runs without a controller or switches.
    smoke = args.scenario == "smoke"
    # Prepare local configuration copies when exercising the workloads on loopback.
    if smoke:
        # Use the current repository as the source of the smoke-test settings.
        team = ROOT
        # Archive both the class definitions and the scenario descriptions for this run.
        for name in ("policies.json", "scenarios.json"):
            # Place each configuration file beside the measurements made with it.
            shutil.copyfile(ROOT / "config" / name, folder / name)
    # For a network experiment, select the team implementation that will run in Mininet.
    else:
        # Resolve either the working tree or the selected team snapshots and record their provenance.
        team = team_sources(args.team_refs, stack, folder)
    # Load the archived scenario settings and traffic classes that will govern this run.
    cfg, policies = load(folder / "scenarios.json"), load(folder / "policies.json")
    # Build a simple event-free timeline of the requested duration for a smoke test.
    case = ({"total_s": args.smoke_seconds, "events": []} if smoke else
            # Otherwise read the full scenario, including its scheduled changes, from configuration.
            cfg["scenarios"][SCENARIOS[args.scenario]])
    # Use the selected case's duration for application runtime and the measurement window.
    duration = case["total_s"]
    # Store that duration in the manifest so analysis can reconstruct the time interval.
    meta["duration_s"] = duration
    # Validate the two configured time intervals for steady-state measurements.
    if args.scenario == "steady":
        # Compare the warm-up plus measurement time with the advertised total.
        if case["warmup_s"] + case["measure_s"] != duration:
            # Reject an inconsistent steady-state schedule before starting any workload.
            raise ValueError("The steady warm-up and measurement windows must add to the run duration.")
        # Record when measured steady-state data begins relative to application launch.
        meta["warmup_s"] = case["warmup_s"]
    # Retrieve the run's recorded routing mode, including LOCAL for a smoke test.
    mode = meta["mode"]
    # Index class definitions by name for quick access to each pair of hosts and its service port.
    hosts = {c["class_id"]: c for c in policies["classes"]}
    # Leave the Mininet network and REST URL unset until a network experiment starts.
    net = base = None
    # Bring up switches and a controller only for scenarios that require them.
    if not smoke:
        # Start the integrated topology and controller in the requested routing mode.
        net, base = start_network(team, policies, cfg, mode, folder, stack)
        # Run and record the directed host-pair reachability test before starting traffic.
        meta["pingall"] = ping_all(net, folder)
        # Use the saved pair counts to produce the console connectivity result.
        pings = meta["pingall"]
        # Print the number of successful source-destination pairs out of the total tested.
        print(f"Connectivity: {pings['sent'] - pings['failed']}/{pings['sent']} ordered host pairs.", flush=True)
    # Route subsequent launches through a manager that logs and cleans up each child process.
    processes = Services(net, folder, stack)
    # Keep probe, TCP and sensor data in separate subdirectories of the run.
    probe_dir, bulk_dir, sensor_dir = (folder / name for name in ("probes", "bulk", "sensor"))
    # Retrieve the interactive class, whose two hosts also serve as probe endpoints.
    inter = hosts["interactive"]
    # Choose the addresses of h1 and h4, or the loopback addresses for the local smoke test.
    h1, h4 = (inter["src_ip"], inter["dst_ip"]) if net is not None else ("127.0.0.1", "127.0.0.1")
    # Give the probe processes the same evidence directory and archived branch configuration.
    probe_args = ("--run-dir", probe_dir, "--config", folder / "policies.json")
    # Start the receiver for the four pinned paths on the interactive destination host.
    processes.launch("probe-server", inter["dst_host"], "probes.py", "server", *probe_args,
                     # Bind the receiver to h4 and leave extra time for calibration, startup and collection.
                     "--bind", h4, "--peer", h1, "--max-seconds", duration + 55)
    # Wait for the probe receiver's readiness message before starting the sending side.
    processes.ready("probe-server", "READY")
    # Start the interactive UDP echo server on its configured destination host.
    endpoint(processes, inter, "interactive_udp.py", "server", "interactive-server")
    # Start the iperf3 receiver on the bulk class's destination host.
    endpoint(processes, hosts["bulk"], "bulk_iperf.py", "server", "bulk-server",
             # Store its TCP evidence and allow time beyond the scheduled application duration.
             "--run-dir", bulk_dir, "--max-seconds", duration + 55)
    # Start the sequenced UDP receiver on the sensor class's destination host.
    endpoint(processes, hosts["sensor"], "sensor_udp.py", "server", "sensor-server",
             # Direct sensor receipts to their own directory and bound the receiver lifetime.
             "--run-dir", sensor_dir, "--max-seconds", duration + 55)
    # Check readiness separately for all three application receivers.
    for label in ("interactive-server", "bulk-server", "sensor-server"):
        # Wait until each receiver has logged its listening message.
        processes.ready(label, "Listening on ")
    # Capture the data-plane and routing baseline when the controller is available.
    if base:
        # Take the reference tables before sending any probes or application traffic.
        # Capture the initial switch flow counters and queue statistics.
        tables(net, folder, "before")
        # Save a matching policy and controller routing observation for reference.
        save(folder / "initial_routes.json", route_view(base, folder))
    # Start the four-path probe sender on the interactive source host.
    processes.launch("probe-client", inter["src_host"], "probes.py", "client", *probe_args,
                     # Bind h1 to the probe sockets and leave time to measure beyond the workload window.
                     "--bind", h1, "--peer", h4, "--duration", duration + 45,
                     # Enable the probe client's calibration period when selected by the caller.
                     *(["--calibrate"] if args.calibrate_probes else []))
    # Start the metrics relay only when a policy REST service is present.
    if base:
        # Run the relay in the VM namespace so it can reach the controller's REST endpoint.
        processes.launch("probe-relay", None, "probes.py", "relay", *probe_args,
                         # Supply the controller URL and a time limit that extends beyond the measurement window.
                         "--url", base, "--max-seconds", duration + 55,
                         # For calibrated runs, configure the relay to use complete windows after calibration.
                         *(["--full-windows", "--after-calibration"] if args.calibrate_probes else []))
    # Choose the marker that anchors the timed probes, accounting for optional calibration.
    marker = probe_dir / ("timed-start.json" if args.calibrate_probes else "client-start.json")
    # Wait for the client to publish its timing marker and identify its log if startup fails.
    wait_for(marker.is_file, f"Missing {marker.name}. See {folder / 'probe-client.log'}.",
             # Give the client additional time when it has to finish the calibration phase.
             20 if args.calibrate_probes else 8)
    # Read the recorded probe timestamps rather than inferring them from process launch time.
    timing = load(marker)
    # Convert the timed probe start from monotonic nanoseconds to seconds.
    probe_start = timing["start_mono_ns"] / 1e9
    # Find the first calibration probe, or use the timed start when calibration is disabled.
    first_probe = timing.get("calibration_start_mono_ns", timing["start_mono_ns"]) / 1e9
    # Wait until the timed probes have had a three-second lead, if that deadline is still ahead.
    time.sleep(max(0, probe_start + 3 - time.monotonic()))
    # Establish the common application-launch reference used for every scenario event.
    t0 = time.monotonic()
    # Measure the lead from the earliest probe, including any calibration interval.
    meta["probe_lead_s"] = t0 - first_probe
    # Measure the lead from the timed probes alone for comparisons across runs.
    meta["timed_probe_lead_s"] = t0 - probe_start
    # Record calibration-specific timing only when calibration was requested.
    if args.calibrate_probes:
        # Calculate the observed length of the calibration phase from the client's timestamps.
        meta["probe_calibration_s"] = probe_start - first_probe
        # Display the measured calibration duration to millisecond precision in seconds.
        print(f"Probe calibration: {meta['probe_calibration_s']:.3f} s. First calibration probe to "
              # Include the total probe lead so the later three-second timed lead can be distinguished.
              f"application launch: {meta['probe_lead_s']:.3f} s.", flush=True)
    # Preserve the monotonic time origin for interpreting all logs on the common timeline.
    meta["start_mono_s"] = t0
    # The receiver can keep draining TCP data after the client's sending period.
    # The watchdog covers connection setup, the timed transfer and report exchange.
    # Give the iperf3 client an additional 30 seconds for setup and result exchange.
    bulk_max_seconds = duration + 30
    # Launch the interactive request sender on the class's source host.
    endpoint(processes, inter, "interactive_udp.py", "client", "interactive-client",
             # Limit it to the selected run duration and capture each sample in interactive.csv.
             "--duration", duration, "--log", folder / "interactive.csv")
    # Start the bulk TCP client using the same launch reference as the UDP clients.
    endpoint(processes, hosts["bulk"], "bulk_iperf.py", "client", "bulk-client",
             # Pass the run duration and the bulk demand in megabits per second from policy configuration.
             "--duration", duration, "--rate-mbps", hosts["bulk"]["demand_mbps"],
             # Pass the wrapper's time limit and the directory shared with the TCP receiver.
             "--max-seconds", bulk_max_seconds, "--run-dir", bulk_dir)
    # Allow the wrapper to report an iperf3 timeout and reap the child before our own guard.
    # Set the runner's own deadline five seconds beyond the wrapper's allowed run time.
    bulk_deadline = time.monotonic() + bulk_max_seconds + 5
    # Start the sequenced sensor sender on the sensor class's source host.
    endpoint(processes, hosts["sensor"], "sensor_udp.py", "client", "sensor-client",
             # Use the same traffic duration and evidence directory as its receiver.
             "--duration", duration, "--run-dir", sensor_dir)
    # Measure how long it took the runner to launch all three client processes.
    meta["client_launch_span_s"] = time.monotonic() - t0
    # Report the application duration and elapsed time since timed probing began.
    print(f"Three applications launched for {duration:g} s, {meta['timed_probe_lead_s']:.3f} s after the timed probes.",
          # Flush the message immediately so an operator can follow the run in real time.
          flush=True)
    # Copy the case's scheduled events into a queue that this run can consume.
    change_events = list(case.get("events", []))
    # Check whether the case includes a change to an application's QoS requirements.
    if "policy_override" in case:
        # Queue that override ten seconds after the common launch reference.
        change_events.append({"at_s": 10, "override": case["policy_override"]})
    # Choose flow-table checkpoints that align with the steady warm-up and measurement windows.
    if args.scenario == "steady":
        # Capture at the end of warm-up and midway through the steady measurement period.
        checkpoints = [case["warmup_s"], case["warmup_s"] + case["measure_s"] / 2]
    # Choose fixed sampling times for the other scenarios.
    else:
        # For long runs, take snapshots around the 30- and 60-second events; use t10 for shorter runs.
        checkpoints = [10, 29, 38, 59, 68] if duration >= 90 else [10]
    # Schedule the first controller poll for the beginning of the workload interval.
    next_poll = t0
    # Track the last observed core-link count so topology messages report changes.
    previous_link_count = None
    # Create separate chronological logs for route polls and applied scenario events.
    with (folder / "routes.jsonl").open("x", encoding="utf-8") as routes, (folder / "events.jsonl").open("x") as events:
        # Keep collecting until the scheduled application interval expires on the monotonic clock.
        while (now := time.monotonic()) < t0 + duration:
            # Convert the current time into seconds since application launch.
            elapsed = now - t0
            # Check whether the next scenario event has reached its scheduled time.
            if change_events and elapsed >= change_events[0]["at_s"]:
                # Remove the due event from the queue so it executes only once.
                event = change_events.pop(0)
                # Timestamp the beginning of the change independently of its scheduled time.
                actual = time.monotonic()
                # Handle changes to policy requirements through the controller API.
                if "override" in event:
                    # Copy the override so removing its class identifier leaves the original event intact for logging.
                    override = dict(event["override"])
                    # Separate the target class name from the actual policy fields to update.
                    class_id = override.pop("class_id")
                    # Submit the override to the class-specific REST endpoint and retain the response.
                    evidence = request(base, "/policies/" + class_id, override)
                # Use the topology tool for scheduled link changes.
                else:
                    # Apply the link settings and collect the tool's verified readback record.
                    evidence = link_event(team, folder, event)
                # Begin the event record with the requested time and actual start offset.
                events.write(json.dumps({"scheduled_s": event["at_s"], "started_s": actual - t0,
                                         # Record when the operation finished and exactly which change was requested.
                                         "completed_s": time.monotonic() - t0, "input": event,
                                         # Include the tool or REST evidence and terminate the JSON Lines record.
                                         "evidence": evidence}) + "\n")
                # Make each completed change visible to anyone following the evidence files during the run.
                events.flush()
            # Poll controller state when network mode is active and the next one-second tick is due.
            if base and now >= next_poll:
                # Read the policy state together with the latest forwarding assignments.
                view = route_view(base, folder)
                # Append this timestamped observation to the routing timeline.
                routes.write(json.dumps(view) + "\n")
                # Publish the observation immediately for live inspection.
                routes.flush()
                # Extract the count of reciprocal core links discovered by the controller.
                count = view["core_links"]
                # Report link discovery only when the observed count changes.
                if count != previous_link_count:
                    # Distinguish a missing link count from a reported count of zero.
                    observed = "unknown" if count is None else count
                    # Print the poll time and compare the observed count with the configured number of core links.
                    print(f"LLDP at {view['mono_ts'] - t0:.1f} s: {observed}/{len(cfg['core_links'])} "
                          # Identify the count as reciprocal discovery and make the status line immediately visible.
                          "reciprocal core links.", flush=True)
                    # Remember this count to suppress duplicate progress messages.
                    previous_link_count = count
                # Advance to the next one-second poll boundary, skipping ticks already missed.
                next_poll += int(max(0, now - next_poll)) + 1
            # Check whether a scheduled flow-table snapshot is due for this network experiment.
            if base and checkpoints and elapsed >= checkpoints[0]:
                # Save switch counters and queue state under the checkpoint's scheduled time label.
                tables(net, folder, f"t{checkpoints.pop(0):g}")
            # Monitor the long-running TCP, sensor and probe senders during the measurement.
            for label in ("bulk-client", "sensor-client", "probe-client"):
                # Read the process exit status without waiting for its transfer to finish.
                rc = processes.procs[label].poll()
                # A running process or a completed success needs no intervention.
                if rc not in (None, 0):
                    # Have the process manager raise the error with the failing child's recent log output.
                    processes.finish(label, 1)
            # Sleep briefly between checks without intentionally sleeping beyond the experiment end.
            time.sleep(min(0.05, max(0, t0 + duration - time.monotonic())))
    # Take final data-plane and routing observations when a controller was used.
    if base:
        # Freeze the final routing evidence at the measurement boundary, before TCP drains.
        # Save the closing flow-counter and queue snapshots used to measure changes during traffic.
        tables(net, folder, "after")
        # Read the last policy, forwarding and link-discovery states at the measurement boundary.
        final_view = route_view(base, folder)
        # Archive these states before waiting for TCP's final report exchange.
        save(folder / "final_routes.json", final_view)
        # Read the discovered core-link count from the end-of-measurement snapshot.
        final_count = final_view["core_links"]
        # Preserve the distinction between unavailable link data and a measured zero.
        observed = "unknown" if final_count is None else final_count
        # Display observed versus configured reciprocal links at the end of the interval.
        print(f"LLDP at measurement end: {observed}/{len(cfg['core_links'])} reciprocal core links.", flush=True)
    # Allow an echo run with zero replies to produce its logs for the analyzer to judge.
    processes.finish("interactive-client", 10, allow=(0, 1))
    # Give the TCP wrapper only the time remaining on the previously established deadline.
    processes.finish("bulk-client", max(0, bulk_deadline - time.monotonic()))
    # Join the sensor sender and the bulk and sensor receiving processes.
    for name in ("sensor-client", "bulk-server", "sensor-server"):
        # Require each of these endpoints to exit successfully within its own ten-second wait.
        processes.finish(name, 10)
    # Ask the probe processes to finish their measurements and close their evidence files.
    (probe_dir / "stop.request").touch()
    # Wait for both ends of the four-path probe exchange to finish.
    for name in ("probe-client", "probe-server"):
        # Allow each probe endpoint up to seven seconds to exit after the stop request.
        processes.finish(name, 7)
    # A network run also has a relay that needs time to finish publishing.
    if base:
        # Wait for the controller-facing metrics relay to exit successfully.
        processes.finish("probe-relay", 6)
    # Pair the TCP and sensor summarizers with their respective sender and receiver records.
    for script, directory in (("bulk_iperf.py", bulk_dir), ("sensor_udp.py", sensor_dir)):
        # Run each workload's own summarizer using the same Python environment.
        subprocess.run([sys.executable, str(ROOT / "workloads" / script),
                        # Require success while keeping routine summary output out of the runner's progress log.
                        "summarize", "--run-dir", str(directory)], check=True, stdout=subprocess.DEVNULL)
    # Convert the sensor sender's monotonic start from nanoseconds to seconds.
    sensor_start = load(sensor_dir / "summary.json")["start_mono_ns"] / 1e9
    # Read the TCP summary that combines iperf3 endpoint data and clock bounds.
    bulk = load(bulk_dir / "summary.json")
    # Extract the lower and upper bounds for the actual TCP sender start.
    tx_first, tx_last = bulk["sender_start_bounds_s"]
    # Use the midpoint of those bounds as the nominal bulk start time.
    bulk_start = (tx_first + tx_last) / 2
    # Decode the structured records interspersed with text in the interactive client's log.
    totals = [json.loads(row) for row in (folder / "interactive-client.log").read_text().splitlines()
              # Keep only lines starting with a JSON object, skipping ordinary status messages.
              if row.startswith("{")]
    # Select the whole-run interactive record rather than a per-window report.
    total = next(row for row in totals if row["event"] == "total")
    # Store the interactive totals separately so analysis can read them directly.
    save(folder / "interactive_total.json", total)
    # Convert the interactive sender's start to the same monotonic seconds as the other clients.
    inter_start = total["start_mono_ns"] / 1e9
    # Collect the two directly recorded UDP starts for comparison with the bounded TCP start.
    udp_starts = [sensor_start, inter_start]
    # Combine them with the estimated TCP midpoint for the nominal timing calculation.
    starts = [*udp_starts, bulk_start]
    # Record the nominal start timestamp of each named traffic class.
    meta["workload_starts_s"] = {"interactive": inter_start, "bulk": bulk_start, "sensor": sensor_start}
    # Measure nominal start spread as the latest start minus the earliest.
    meta["measured_start_spread_s"] = max(starts) - min(starts)
    # Preserve the receiver-side interval alignment uncertainty in milliseconds.
    meta["bulk_alignment_uncertainty_ms"] = bulk["alignment_uncertainty_ms"]
    # Keep both ends of the TCP sender's start interval for conservative timing checks.
    meta["bulk_sender_start_bounds_s"] = [tx_first, tx_last]
    # Record how the TCP sender start interval was obtained for this particular run.
    meta["bulk_sender_clock_source"] = bulk["sender_clock_source"]
    # Use the h2 sender to check application start times and h5 to align receiver intervals.
    # Take the largest start spread consistent with either end of the TCP sender's bounds.
    meta["max_start_spread_s"] = max(max(udp_starts + [t]) - min(udp_starts + [t])
                                     # Run that calculation once at the earliest and once at the latest plausible TCP start.
                                     for t in (tx_first, tx_last))
    # Print the interactive start relative to the common launch reference.
    print(f"Application starts from t0: interactive {inter_start - t0:.3f} s, "
          # Show the full TCP start interval alongside the measured sensor start.
          f"bulk [{tx_first - t0:.3f}, {tx_last - t0:.3f}] s, sensor {sensor_start - t0:.3f} s. "
          # Report the worst-case launch spread and the method that bounded the TCP start.
          f"Maximum spread {meta['max_start_spread_s']:.3f} s ({bulk['sender_clock_source']}).", flush=True)


# Parse the CLI, collect all repetitions and run the analyzer once on the resulting evidence.
def main():
    # Use the module description in the command-line help.
    parser = argparse.ArgumentParser(description=__doc__)
    # Offer the loopback smoke test and the named network scenarios.
    parser.add_argument("--scenario", choices=("smoke", *SCENARIOS), default="smoke")
    # Select single-path B0, fixed per-class B1 or adaptive B2 forwarding.
    parser.add_argument("--mode", choices=("B0", "B1", "B2"), default="B2")
    # Allow an explicit request to use the team branches already fetched on this machine.
    parser.add_argument("--team-refs", action="store_true",
                        # Explain that branch snapshots are staged in a temporary directory for the run.
                        help="Use the fetched Asma, Qingyuan and Andrew branch snapshots in a temporary folder.")
    # Set the duration of the loopback-only smoke test in seconds.
    parser.add_argument("--smoke-seconds", type=int, default=6, help="Loopback traffic duration.")
    # Make the extra probe calibration phase an opt-in command-line switch.
    parser.add_argument("--calibrate-probes", action="store_true",
                        # Describe the eight-second interval before timed probing begins.
                        help="Collect an eight-second calibration before starting the timed probes. "
                             # Explain the accompanying use of complete forward-loss windows for policy updates.
                             "Use complete forward-loss windows for the policy.")
    # Choose how many independent runs to collect under this invocation.
    parser.add_argument("--repeat", type=int, default=1)
    # Accept an explicit new output directory for the run or its set of repetitions.
    parser.add_argument("--out", type=Path, help="New evidence directory (new parent for repeated runs).")
    # Obtain the validated argument types and selected option values from the CLI.
    args = parser.parse_args()
    # Automatically re-exec under ~/sdn-venv when sudo resets PATH to system Python.
    ensure_venv_python(("os_ken",))
    # Reject a nonpositive repeat count or a smoke duration shorter than two seconds.
    if args.repeat < 1 or args.smoke_seconds < 2:
        # Report the allowed minimum values through the CLI before creating any evidence files.
        parser.error("Choose at least one repetition and at least two smoke-test seconds.")
    # Check effective privileges for scenarios that create a Mininet network.
    if args.scenario != "smoke" and os.geteuid() != 0:
        # Explain the need for root access with the project's Python environment.
        parser.error("Mininet needs sudo with the project's Python interpreter.")
    # Reserve the infeasible-policy test for the adaptive policy mode.
    if args.scenario == "infeasible" and args.mode != "B2":
        # Report the unsupported scenario and mode combination before starting services.
        parser.error("The infeasible-policy scenario uses B2.")
    # Check whether the TCP workload can invoke iperf3 through the current PATH.
    if shutil.which("iperf3") is None:
        # Stop with an explicit dependency error when the iperf3 executable cannot be found.
        parser.error("The bulk workload needs iperf3 on PATH.")
    # Use the supplied output location or create a name under the repository's raw results tree.
    base = (args.out or ROOT / "results" / "raw" /
            # Include the scenario, requested mode and timestamp in the default name and resolve it.
            f"{args.scenario}-{args.mode}-{datetime.now():%Y%m%d-%H%M%S-%f}").resolve()
    # Create the evidence root exclusively so a rerun cannot overwrite an earlier experiment.
    base.mkdir(parents=True, exist_ok=False)
    # Number each requested repetition starting at one.
    for index in range(1, args.repeat + 1):
        # For repeated runs, keep each repetition's evidence in a separate numbered subdirectory.
        out = base if args.repeat == 1 else base / f"run-{index:02}"
        # A single run already owns the output root, but repetitions need child directories.
        if args.repeat > 1:
            # Create the new directory that will hold this repetition's files.
            out.mkdir()
        # Initialize the manifest with the running state, selected scenario and repetition number.
        manifest = {"state": "running", "scenario": args.scenario, "repetition": index,
                    # Label loopback runs LOCAL and retain the chosen forwarding mode for network runs.
                    "mode": "LOCAL" if args.scenario == "smoke" else args.mode}
        # Display the evidence location before starting potentially long-running measurements.
        print(f"Evidence: {out}", flush=True)
        # Write the initial manifest so an interrupted run still has an identifiable starting state.
        save(out / "manifest.json", manifest)
        # Track completion or failure while preserving both the manifest and cleanup obligations.
        try:
            # Scope this repetition's cleanup callbacks to the duration of its collection.
            with ExitStack() as stack:
                # Start the workloads, run the scenario and update the manifest with measured timings.
                collect(args, out, manifest, stack)
            # Mark the run collected after collection returns and its managed resources are released.
            manifest["state"] = "collected"
        # Record interruptions as well as ordinary failures so the manifest reflects the run's outcome.
        except BaseException as error:
            # Store a readable failure reason, falling back to its exception type when necessary.
            manifest.update(state="failed", error=str(error) or type(error).__name__)
            # Propagate the original exception after recording its cause.
            raise
        # Write the final manifest regardless of whether collection succeeded.
        finally:
            # Persist the final state and timing or diagnostic fields accumulated by the run.
            save(out / "manifest.json", manifest)
        # Announce completed collection before the separate analysis checks have run.
        print(f"COLLECTED: {args.scenario}, {manifest['mode']}; {out}", flush=True)
    # Run the analyzer on the output root so repeated runs are summarized together.
    return subprocess.run([sys.executable, str(ROOT / "scripts" / "analyze.py"), str(base),
                           # Write the analysis without plots and propagate the analyzer's status to the caller.
                           "--out", str(base / "analysis"), "--no-plots"]).returncode


# Start the command-line workflow only when this module is executed directly.
if __name__ == "__main__":
    # Handle common dependency, input and execution errors at the CLI boundary.
    try:
        # Return the analyzer's exit status to the shell.
        sys.exit(main())
    # Catch the anticipated failures from loading configurations, starting processes and running tools.
    except (ImportError, OSError, RuntimeError, ValueError, KeyError, subprocess.SubprocessError) as error:
        # Display a concise experiment failure message and exit with an unsuccessful status.
        sys.exit(f"Experiment failed: {error}")
