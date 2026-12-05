#!/usr/bin/env python3
"""Run a paced TCP transfer from h2 to h5 and export receiver-side goodput."""

# Parse the server, client, and summary commands.
import argparse
# Write receiver measurements as a table with a stable column order.
import csv
# Read iperf3 reports and serialize the derived results.
import json
# Reject non-finite durations and rates before calculating goodput.
import math
# Handle a shutdown request from the experiment runner.
import signal
# Run the measured endpoint in a child process with a time limit.
import subprocess
# Reuse the current Python interpreter and report command-line exit status.
import sys
# Use the VM's monotonic clock for deadlines and cross-workload timing.
import time
# Build paths to evidence files and Linux process information.
from pathlib import Path


# Start with the columns shared by the workload logs, including payload size in bytes.
FIELDS = ("class_id", "mono_ts", "seq", "send_mono_ns", "recv_mono_ns", "payload_bytes",
          # Include UDP-only columns for schema compatibility and TCP interval fields for goodput.
          "rtt_ms", "lost", "interval_s", "goodput_mbps", "relative_start_s", "relative_end_s")


# Load one of the endpoint's JSON evidence files.
def read(path):
    # Decode its UTF-8 contents into Python values.
    return json.loads(path.read_text(encoding="utf-8"))


# Check whether this particular process owns the requested listening port.
def owned_listener(pid, port):
    """Detect this server's listening socket without opening a control connection."""
    # Inspect the process's descriptors and its network namespace through procfs.
    root = Path("/proc") / str(pid)
    # Allow for the process or one of its descriptors disappearing during inspection.
    try:
        # Collect descriptor targets so a socket inode can be matched to this process.
        inodes = {p.readlink().name for p in (root / "fd").iterdir()}
        # Skip the header and inspect the IPv4 TCP entries in the process's network namespace.
        for row in (root / "net/tcp").read_text().splitlines()[1:]:
            # Separate the local address, state, and inode columns in the kernel record.
            fields = row.split()
            # Match the hexadecimal local port and TCP LISTEN state (0A).
            if (int(fields[1].split(":")[1], 16) == port and fields[3] == "0A"
                    # Require the matching socket inode to appear among the child's descriptors.
                    and f"socket:[{fields[9]}]" in inodes):
                # Report readiness once port, state, and ownership all match.
                return True
    # Handle a procfs entry disappearing between the directory and descriptor reads.
    except FileNotFoundError:
        # Fall through to the same result as a socket that has not started listening.
        pass
    # Let the caller retry or notice that the child has exited.
    return False


# Launch one end of the bulk transfer and retain the raw iperf3 evidence.
def run_endpoint(args):
    # Use the same run directory for this trial's client and server artifacts.
    folder = args.run_dir
    # Select receiver behavior for the server role and sender behavior for the client.
    server = args.role == "server"
    # Give the receiver responsibility for creating the trial directory.
    if server:
        # Require a new directory so files from different transfers cannot be mixed.
        folder.mkdir(parents=True, exist_ok=False)
    # Keep the endpoint's native JSON output under its role name.
    raw = folder / f"{args.role}.json"
    # Request IPv4, JSON output, one-second reports, the chosen port, and a local bind address.
    options = ["iperf3", "-4", "-J", "-i", "1", "-p", str(args.port), "-B", args.bind]
    # Configure the h5 receiver to accept the bulk transfer.
    if server:
        # Listen as a one-off server so the process exits after this test.
        options.extend(["-s", "-1"])
    # Supply the transfer settings when running the h2 sender.
    else:
        # Connect to the peer and pace TCP at the requested Mbps for the given duration.
        options.extend(["-c", args.peer, "-t", str(args.duration), "-b", f"{args.rate_mbps}M"])
    # Save the endpoint's diagnostics separately from its JSON report.
    error_file = folder / f"{args.role}.err"
    # Reserve a file for the native stream-creation and test-start timestamps.
    marker = folder / f"{args.role}-clock.json"
    # Launch the sibling timing helper with the iperf3 arguments and clock-marker path.
    command = [sys.executable, str(Path(__file__).with_name("iperf_clock.py")), args.role, str(marker), *options]
    # Create the two evidence files exclusively and route each child stream to the right file.
    with raw.open("x", encoding="utf-8") as stdout, error_file.open("x", encoding="utf-8") as stderr:
        # Record the monotonic time just before launching the child.
        started = time.monotonic_ns()
        # Start the endpoint asynchronously so the parent can monitor readiness and enforce timeouts.
        child = subprocess.Popen(command, stdout=stdout, stderr=stderr)
        # Keep child cleanup active through receiver startup and completion.
        try:
            # Wait for a listening socket before telling the runner to start the client.
            if server:
                # Give the receiver five seconds to bind and listen.
                deadline = time.monotonic() + 5
                # Keep checking only while the child is alive and its socket is not ready.
                while child.poll() is None and not owned_listener(child.pid, args.port):
                    # Check elapsed startup time against the readiness deadline.
                    if time.monotonic() >= deadline:
                        # Report a receiver startup failure separately from a transfer timeout.
                        raise RuntimeError("iperf3 did not open its listening socket within five seconds.")
                    # Wait 20 ms between checks to avoid spinning while iperf3 initializes.
                    time.sleep(0.02)
                # Announce readiness only if the receiver is still running after the polling loop.
                if child.poll() is None:
                    # Flush the listening message so the parent runner can see it immediately.
                    print(f"Listening on {args.bind}:{args.port}", flush=True)
            # Wait for the child to finish the transfer and exchange its final reports.
            try:
                # Capture the exit code and bound the wait using this endpoint's configured limit.
                status = child.wait(timeout=args.max_seconds)
            # Handle a child that is still running when the wait expires.
            except subprocess.TimeoutExpired as error:
                # Identify which endpoint exceeded the limit and how much time was allowed.
                raise RuntimeError(f"iperf3 {args.role} exceeded its {args.max_seconds} s wall-clock "
                                   # Point to its raw output and diagnostics while preserving the original timeout exception.
                                   f"limit. See {raw} and {error_file}.") from error
            # Timestamp completion on the same clock used at launch.
            ended = time.monotonic_ns()
        # Clean up any unfinished endpoint even if startup or the transfer fails.
        finally:
            # Signal only a child that is still running.
            if child.poll() is None:
                # Request termination before resorting to a forced kill.
                child.terminate()
                # Allow the child a short grace period after the termination request.
                try:
                    # Wait up to two seconds for the endpoint to exit.
                    child.wait(timeout=2)
                # Escalate if the process does not exit during that grace period.
                except subprocess.TimeoutExpired:
                    # Force the endpoint to stop.
                    child.kill()
                    # Reap the killed child before leaving the run.
                    child.wait()
    # Parse the native report after the output files have been closed.
    try:
        # Load the role-specific iperf3 JSON document.
        document = read(raw)
    # Translate incomplete or malformed JSON into a workload error.
    except json.JSONDecodeError as error:
        # Prefer the child's diagnostic message when no valid report could be parsed.
        detail = error_file.read_text(encoding="utf-8").strip() or "No complete JSON report"
        # Include the affected role and raw evidence path in the failure.
        raise RuntimeError(f"iperf3 {args.role}: {detail}. See {raw}.") from error
    # Treat both a nonzero process exit and a reported iperf3 error as failures.
    if status or document.get("error"):
        # Surface the iperf3 error or exit code along with the report location.
        raise RuntimeError(f"iperf3 {args.role}: {document.get('error', status)}. See {raw}.")
    # Create a separate timing record for the successful endpoint.
    with (folder / f"{args.role}-time.json").open("x", encoding="utf-8") as stream:
        # Store the launch and completion bounds in monotonic nanoseconds.
        json.dump({"start_ns": started, "end_ns": ended}, stream)


# Locate an endpoint's interval origin relative to the other workloads on the VM.
def start_bounds(folder, role, earliest, elapsed):
    """Bound this endpoint's interval origin on the shared VM monotonic clock."""
    # Convert the recorded completion timestamp to monotonic seconds.
    end = read(folder / f"{role}-time.json")["end_ns"] / 1e9
    # Look for the optional timestamps produced by the native iperf3 callbacks.
    marker = folder / f"{role}-clock.json"
    # Prefer those narrower bounds when the helper recorded them.
    if marker.is_file():
        # Read the callback values for this endpoint.
        data = read(marker)
        # Convert both timestamps to seconds, preserving their order as lower and upper bounds.
        lower, upper = (data[key] / 1e9 for key in ("stream_created_ns", "test_started_ns"))
        # Check that the callback timestamps are ordered and lie inside the allowed time span.
        if not earliest <= lower <= upper <= end:
            # Reject an inconsistent clock record before using it to align measurements.
            raise ValueError(f"Inconsistent native iperf3 {role} start timestamps.")
        # Return the native time bounds with a label describing their origin.
        return lower, upper, "iperf3 stream creation and test start"
    # Estimate the latest possible start by subtracting measured duration from process completion.
    upper = end - elapsed
    # Allow up to two milliseconds of rounding discrepancy against the earliest possible start.
    if upper < earliest - 0.002:
        # Reject a larger discrepancy between wrapper timing and iperf3's reported duration.
        raise ValueError(f"Inconsistent process-time bounds for the iperf3 {role}.")
    # Clamp a small rounding discrepancy to a zero-width interval and label the fallback.
    return earliest, max(upper, earliest), "process launch and exit"


# Convert both endpoint reports into interval measurements and a session summary.
def measurements(folder):
    # Read the receiver and sender files in that order.
    server, client = (read(folder / name) for name in ("server.json", "client.json"))
    # Use the receiver's start record for connection details and transfer settings.
    start = server["start"]
    # Check that both reports identify the same session using iperf3's cookie.
    if not start.get("cookie") or start["cookie"] != client["start"].get("cookie"):
        # Stop rather than combine records from unrelated connections.
        raise ValueError("iperf3 client and server session identifiers differ.")
    # Read the protocol, direction, target bitrate, and duration recorded by iperf3.
    test = start["test_start"]
    # Require TCP with data flowing from client to server in one direction.
    if test["protocol"] != "TCP" or test["reverse"] or test.get("bidir"):
        # Reject reports whose protocol or direction would invalidate the h5 goodput measurement.
        raise ValueError("The bulk class requires a forward TCP transfer.")
    # Keep the server's aggregate for each interval that iperf3 included in the test.
    intervals = [i["sum"] for i in server["intervals"] if not i["sum"].get("omitted")]
    # Require at least one interval and an explicit receiver role for every interval.
    if not intervals or any(i.get("sender") is not False for i in intervals):
        # Explain why a missing or sender-side interval cannot be used.
        raise ValueError("A TCP receiver interval report is required from h5.")
    # Use client process launch as the earliest possible start of the transfer.
    launch = read(folder / "client-time.json")["start_ns"] / 1e9
    # Bound h5's interval origin using the end of its last interval.
    first, last, receiver_clock = start_bounds(folder, "server", launch, intervals[-1]["end"])
    # Bound h2's transfer start separately using the client's total send duration.
    tx_first, tx_last, sender_clock = start_bounds(folder, "client", launch, client["end"]["sum_sent"]["seconds"])
    # Place receiver intervals at the midpoint of their start-time bounds.
    origin = (first + last) / 2
    # Collect one output record per measured receiver interval.
    rows = []
    # Process the h5 intervals in the order recorded by iperf3.
    for interval in intervals:
        # Read the actual interval duration and the payload bytes delivered during it.
        duration, size = interval["seconds"], interval["bytes"]
        # Reject unusable durations and negative byte counts before computing a rate.
        if not math.isfinite(duration) or duration <= 0 or size < 0:
            # Identify malformed receiver evidence instead of exporting an invalid goodput value.
            raise ValueError("A receiver interval has invalid duration or byte count.")
        # TCP intervals have no application packet ID, per-packet RTT, or loss flag.
        # Append the measurements for this receiver interval.
        rows.append({
            # Label the workload and express the interval end on the shared monotonic clock.
            "class_id": "bulk", "mono_ts": origin + interval["end"],
            # Leave per-datagram identifiers and timestamps empty for TCP interval records.
            "seq": None, "send_mono_ns": None, "recv_mono_ns": None,
            # Keep the measured payload size and duration. Per-packet RTT and loss are unavailable.
            "payload_bytes": size, "rtt_ms": None, "lost": None, "interval_s": duration,
            # Divide delivered payload bits by elapsed seconds and convert to decimal Mbps.
            "goodput_mbps": size * 8 / duration / 1e6,
            # Retain iperf3's relative time bounds alongside the aligned timestamp.
            "relative_start_s": interval["start"], "relative_end_s": interval["end"],
        # Finish the row for this interval before moving to the next one.
        })
    # Use h5's whole-session totals for the summary goodput.
    rx = server["end"]["sum_received"]
    # Apply the same duration and byte-count checks to the session totals.
    if not math.isfinite(rx["seconds"]) or rx["seconds"] <= 0 or rx["bytes"] < 0:
        # Reject invalid session totals before calculating the summary rate.
        raise ValueError("The receiver summary has invalid duration or byte count.")
    # Take endpoint addresses and the destination port from the receiver's connection record.
    connection = start["connected"][0]
    # Assemble one session-level record for the experiment summary.
    summary = {
        # Identify the bulk class and the endpoint used to measure delivered data.
        "class_id": "bulk", "source": "iperf3 TCP receiver",
        # Interpret the remote peer as h2 and the local server as h5.
        "sender_ip": connection["remote_host"], "receiver_ip": connection["local_host"],
        # Record the actual server port and convert the requested bitrate to decimal Mbps.
        "receiver_port": connection["local_port"], "target_mbps": test["target_bitrate"] / 1e6,
        # Keep the requested duration for comparison with the receiver's measured duration.
        "requested_duration_s": test["duration"],
        # Preserve the two receiver totals used to calculate whole-session goodput.
        "receiver_bytes": rx["bytes"], "receiver_seconds": rx["seconds"],
        # Compute the whole-transfer rate from total payload bits and total receiver time.
        "goodput_mbps": rx["bytes"] * 8 / rx["seconds"] / 1e6,
        # Record the client's TCP retransmission count when iperf3 supplies it.
        "sender_retransmits": client["end"]["sum_sent"].get("retransmits"),
        # Expose the receiver's estimated time origin for alignment with other workload logs.
        "start_mono_s_estimate": origin,
        # Convert half the receiver start-interval width from seconds to milliseconds.
        "alignment_uncertainty_ms": (last - first) * 500,
        # Record which timing method supplied the bounds for each endpoint.
        "receiver_clock_source": receiver_clock, "sender_clock_source": sender_clock,
        # Keep both sender bounds so the runner can check the spread of application start times.
        "sender_start_bounds_s": [tx_first, tx_last],
    # Finish the session record with measurement and timing evidence together.
    }
    # Return both the per-interval data and the whole-session summary.
    return rows, summary


# Export a completed run in the caller's requested format.
def summarize(args):
    # Derive both forms of output from the paired endpoint evidence.
    rows, summary = measurements(args.run_dir)
    # Open the interval output with explicit newline handling for CSV or JSON Lines.
    with (args.run_dir / f"bulk.{args.format}").open("w", encoding="utf-8", newline="") as output:
        # Select the tabular format when the caller requests CSV.
        if args.format == "csv":
            # Give the CSV writer the project's fixed column order.
            writer = csv.DictWriter(output, fieldnames=FIELDS)
            # Write the column names before the interval records.
            writer.writeheader()
            # Export the measurements in receiver interval order.
            writer.writerows(rows)
        # Use newline-delimited JSON for the other supported output format.
        else:
            # Serialize each interval independently for line-by-line reading.
            for row in rows:
                # End each JSON object with a newline to delimit the next interval.
                output.write(json.dumps(row) + "\n")
    # Save an indented whole-session summary separately from the interval data.
    (args.run_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    # Also show the summary on the terminal for the operator.
    print(json.dumps(summary, indent=2))


# Parse a bulk-workload command and dispatch it to an endpoint or the report exporter.
def main():
    # Use the module description in the command-line help.
    parser = argparse.ArgumentParser(description=__doc__)
    # Require a named operation and store its name in the role field.
    roles = parser.add_subparsers(dest="role", required=True)
    # Create the receiver, sender, and report commands.
    server, client, report = [roles.add_parser(r) for r in ("server", "client", "summarize")]
    # Give all three operations the same evidence-directory argument.
    for role in (server, client, report):
        # Require an explicit filesystem path for each run's evidence.
        role.add_argument("--run-dir", type=Path, required=True)
    # Assign the default Mininet addresses to the receiver on h5 and the sender on h2.
    for role, address in ((server, "10.0.0.5"), (client, "10.0.0.2")):
        # Allow either endpoint's local bind address to be overridden.
        role.add_argument("--bind", default=address)
        # Use TCP port 5002 by default to match the controller's bulk traffic rule.
        role.add_argument("--port", type=int, default=5002)
    # Allow the server up to 180 seconds by default, including its wait for a client.
    server.add_argument("--max-seconds", type=int, default=180)
    # Let callers override the client's wall-clock limit in whole seconds.
    client.add_argument("--max-seconds", type=int,
                        # Document the allowance for connection setup and report exchange outside the send interval.
                        help="Wall-clock limit including setup and report exchange (default: duration + 15).")
    # Direct the sender to h5 unless the caller supplies another receiver address.
    client.add_argument("--peer", default="10.0.0.5")
    # Set the default sending duration to 70 seconds.
    client.add_argument("--duration", type=int, default=70)
    # Set the default offered TCP rate to 25 Mbps.
    client.add_argument("--rate-mbps", type=float, default=25)
    # Let the operator choose CSV or JSON Lines for the per-interval output.
    report.add_argument("--format", choices=("csv", "jsonl"), default="csv")
    # Read the selected operation and its options from the command line.
    args = parser.parse_args()
    # Handle post-processing without setting up a network endpoint.
    if args.role == "summarize":
        # Write the interval records and summary from the saved run.
        return summarize(args)
    # Keep the requested TCP port within the usable nonzero port range.
    if not 1 <= args.port <= 65535:
        # Report invalid port values through argparse before launching iperf3.
        parser.error("--port must be in 1..65535")
    # For clients, check the sending duration and reject non-finite target rates.
    if args.role == "client" and (args.duration < 1 or not math.isfinite(args.rate_mbps)
                                  # Also reject zero or negative pacing rates.
                                  or args.rate_mbps <= 0):
        # Explain the required sender parameters in the command-line error message.
        parser.error("The sending duration and pacing rate must be positive.")
    # Supply a time limit when the client has no explicit override.
    if args.max_seconds is None:
        # Allow fifteen seconds beyond the sending duration for setup and teardown.
        args.max_seconds = args.duration + 15
    # Require a positive limit and leave time beyond the client's transfer interval.
    if args.max_seconds < 1 or (args.role == "client" and args.max_seconds <= args.duration):
        # Tell the caller which timeout constraint must be satisfied.
        parser.error("--max-seconds must be positive and exceed the client's sending duration")
    # Run the validated server or client configuration.
    run_endpoint(args)


# Handle a termination request using Python's interruption path.
def stop(_signal, _frame):
    # Trigger normal exception unwinding so child cleanup can run.
    raise KeyboardInterrupt


# Enable the command-line entry point when the file is executed directly.
if __name__ == "__main__":
    # Route SIGTERM through the same cleanup path as a keyboard interrupt.
    signal.signal(signal.SIGTERM, stop)
    # Translate expected command failures into concise terminal feedback.
    try:
        # Run the selected operation with the supplied arguments.
        main()
    # Handle operator interrupts and SIGTERM delivered through the registered handler.
    except KeyboardInterrupt:
        # Exit with the conventional interruption status.
        sys.exit(130)
    # Catch expected filesystem, report-format, and subprocess failures.
    except (OSError, ValueError, KeyError, IndexError, RuntimeError, subprocess.SubprocessError) as error:
        # Show the bulk-specific diagnostic and return a nonzero command exit status.
        sys.exit(f"Bulk workload error: {error}")
