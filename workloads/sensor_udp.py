#!/usr/bin/env python3
"""Send paced sensor readings and reconcile h3's actual sends with h6's receipts.

Run server and client in Mininet namespaces that share a VM and a run directory.
The UDP stream is one-way. The shared files coordinate capture and carry no readings.
"""

# Parse the server, client, and summary commands and their role-specific settings.
import argparse
# Write one measurement row per transmitted sensor reading in CSV format.
import csv
# Encode the shared run ledgers, summary, and optional JSON Lines output.
import json
# Check that the requested run duration is finite before converting it to nanoseconds.
import math
# Record the process ID of the sender that claimed this run directory.
import os
# Wait for incoming datagrams while periodically checking whether the sender has finished.
import select
# Send and receive one-way UDP traffic in the Mininet host namespaces.
import socket
# Encode and decode the fixed binary header carried by each sensor reading.
import struct
# Pass completion codes and diagnostic messages back to the experiment runner.
import sys
# Pace transmissions and timestamp both endpoints with the VM's monotonic clock.
import time
# Give each run a distinct identifier so stale packets can be rejected.
import uuid
# Let the file-writing helper commit a finished file after the caller leaves its context.
from contextlib import contextmanager
# Construct the shared ledger and report filenames from the run directory.
from pathlib import Path


# Convert between monotonic nanosecond timestamps and durations expressed in seconds.
NS_PER_S = 1_000_000_000
# Schedule one reading every 5 ms, or 200 readings per second when h3 keeps up.
PERIOD_NS = 5_000_000
# Allow 100 ms for final arrivals and use the same interval to flag late gap fills.
GRACE_NS = 100_000_000
# Use 125 payload bytes per reading, giving a nominal payload rate of 0.2 Mbps.
PAYLOAD_BYTES = 125
# Use network byte order so both endpoints decode the UUID and two unsigned 64-bit fields identically.
HEADER = struct.Struct("!16sQQ")  # Run UUID, sequence number and sender monotonic time.
# Fill the bytes after the header with zeros to reach the fixed UDP payload size.
PADDING = bytes(PAYLOAD_BYTES - HEADER.size)
# Start the CSV column order with the traffic class, time, sequence number, and endpoint timestamps.
FIELDS = ("class_id", "mono_ts", "seq", "send_mono_ns", "recv_mono_ns",
          # Follow the identifying fields with the payload length, RTT slot, and delivery flags.
          "payload_bytes", "rtt_ms", "lost", "reordered", "late_after_gap")


# Enable callers to use a with block when publishing a ledger or measurement file.
@contextmanager
# Accept the final output path and manage a temporary file in the same directory.
def output_file(path):
    """Publish a complete file so other namespaces never read a partial ledger."""
    # Give the temporary file a unique name alongside the final file for an atomic rename.
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    # Arrange for the temporary path to be cleaned up even if writing fails.
    try:
        # Create the file exclusively and let the CSV or JSON writer control line endings.
        with temporary.open("x", encoding="utf-8", newline="") as stream:
            # Give the caller the open stream while the final path remains untouched.
            yield stream
        # Make the completed file visible at its final path after the stream closes.
        temporary.replace(path)
    # Run the temporary-file cleanup after either a successful publication or an exception.
    finally:
        # Remove an unfinished file if one remains after the attempted rename.
        temporary.unlink(missing_ok=True)


# Write a complete JSON value using the same publication procedure for each ledger.
def publish(path, value):
    # Obtain the temporary output stream for this JSON file.
    with output_file(path) as stream:
        # Emit compact JSON and reject non-finite numbers that would make the ledger nonstandard.
        json.dump(value, stream, separators=(",", ":"), allow_nan=False)
        # Terminate the JSON document with a newline for command-line inspection.
        stream.write("\n")


# Read a ledger after the other process has published it.
def read_json(path):
    # Decode the UTF-8 file into the Python data structure used by the workload.
    return json.loads(path.read_text(encoding="utf-8"))


# Capture h3's one-way sensor readings at h6 until the run and drain interval end.
def receive(args):
    # Open an IPv4 datagram socket that closes when capture ends.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        # Listen on the receiver's configured address and sensor service port.
        sock.bind((args.bind, args.port))
        # A fresh directory prevents a previous run's completion signal or data being reused.
        # Create the receive directory after binding so its ready file can signal a usable socket.
        args.run_dir.mkdir(parents=True, exist_ok=False)
        # Generate the run UUID that h3 must put in its packets.
        token = uuid.uuid4()
        # Record when the receiver starts its maximum capture window.
        start = time.monotonic_ns()
        # Publish the run token and start time so the client can join this capture.
        publish(args.run_dir / "ready.json", {"run": token.hex, "start_ns": start})
        # Flush the listening status immediately for the harness or operator.
        print(f"Listening on {args.bind}:{args.port}", flush=True)
        # Calculate the latest time the receiver may remain active.
        cutoff = start + round(args.max_seconds * NS_PER_S)
        # Allow the first check for the sender's ledger to happen immediately.
        next_check = start
        # Keep the capture incomplete until the sender's full drain window can fit before the timeout.
        sender_complete = False
        # Keep valid arrivals in receive order so duplicates and reordering can be measured later.
        receipts = []
        # Use the sender's final ledger as the signal that its transmission loop has finished.
        sent_path = args.run_dir / "sent.json"
        # Keep listening until the current capture deadline is reached.
        while time.monotonic_ns() < cutoff:
            # Read the current monotonic time to decide whether another ledger check is due.
            now = time.monotonic_ns()
            # Poll for completion only while the end of the run is still unconfirmed.
            if not sender_complete and now >= next_check:
                # Space filesystem checks 20 ms apart even when datagrams arrive more frequently.
                next_check = now + 20_000_000
                # Look for the final send ledger, which appears only after the client publishes it.
                if sent_path.exists():
                    # Load the sender's run identity and transmission end time.
                    sender = read_json(sent_path)
                    # Match the ledger's run identity to the capture that owns this socket.
                    if sender["run"] != token.hex:
                        # Reject a ledger from a different run before using its deadline or evidence.
                        raise ValueError("Sender and receiver run IDs differ.")
                    # Keep accepting packets for the grace interval following the sender's scheduled end.
                    deadline = sender["end_ns"] + GRACE_NS
                    # Mark the full drain as available only if its deadline fits inside the receiver's time limit.
                    sender_complete = deadline <= cutoff
                    # Stop at the earlier of the receiver timeout and the sender's drain deadline.
                    cutoff = min(cutoff, deadline)
            # Bound each socket wait by 20 ms and the remaining capture time.
            wait = min(0.02, max(0, cutoff - time.monotonic_ns()) / NS_PER_S)
            # Read a packet only when select reports that the receiver socket is ready.
            if select.select([sock], [], [], wait)[0]:
                # Read one extra byte of capacity so an oversized datagram fails the length check.
                data, peer = sock.recvfrom(PAYLOAD_BYTES + 1)
                # Timestamp the arrival immediately after reading the datagram.
                rx_ns = time.monotonic_ns()
                # Check both the fixed payload length and the expected source IPv4 address.
                if len(data) != PAYLOAD_BYTES or peer[0] != args.peer:
                    # Ignore unrelated traffic before attempting to decode its header.
                    continue
                # Extract the run token, sequence number, and h3 send timestamp from the header.
                run, seq, sent_ns = HEADER.unpack_from(data)
                # Require this run's token, a positive sequence number, and the expected padding.
                if run == token.bytes and seq > 0 and data[HEADER.size:] == PADDING:
                    # Save the arrival with both endpoint timestamps for later sequence matching.
                    receipts.append((seq, sent_ns, rx_ns))
        # Publish the receiver's evidence when its capture window closes.
        publish(args.run_dir / "receipts.json", {
            # Store the run ID and completion flag alongside the ordered list of arrivals.
            "run": token.hex, "complete": sender_complete, "arrivals": receipts,
        # Finish publishing the receiver ledger before reporting any incomplete capture.
        })
        # Check whether the client finished and the configured capture allowed its full grace interval.
        if not sender_complete:
            # Report an incomplete measurement so missing receipts cannot be treated as proven losses.
            raise RuntimeError("Capture ended before the sender and its reorder grace finished.")


# Generate the paced stream on h3 and record the sequence of actual sends.
def send(args):
    # Read the ready file published by the bound receiver before starting the stream.
    ready = read_json(args.run_dir / "ready.json")
    # Recover the receiver's UUID so its binary value can be embedded in every datagram.
    token = uuid.UUID(hex=ready["run"])
    # Exclusive creation also prevents two senders from using the same sequence space.
    # Claim this run for one sender using exclusive creation of its startup marker.
    with (args.run_dir / "client.started").open("x", encoding="ascii") as stream:
        # Identify the client process in the marker for later inspection.
        stream.write(f"{os.getpid()}\n")
    # Give h3 its own IPv4 UDP socket for the duration of the send loop.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        # Bind to the selected source IP and let the OS choose an ephemeral source port.
        sock.bind((args.bind, 0))
        # Reuse the receiver's IP and service port as the destination for each reading.
        peer = (args.peer, args.port)
        # Keep the send timestamps in sequence order for comparison with h6's receipts.
        times = []
        # Anchor the pacing schedule to the first reading's planned transmission time.
        start = next_send = time.monotonic_ns()
        # Compute the end of the requested sending interval on the same monotonic clock.
        end = start + round(args.duration * NS_PER_S)
        # Send readings only from scheduled slots that fall inside the requested duration.
        while next_send < end:
            # Measure how much time remains before the next slot.
            remaining = next_send - time.monotonic_ns()
            # Sleep only when the sender has reached a slot early.
            if remaining > 0:
                # Convert the remaining nanoseconds to seconds for the sleep call.
                time.sleep(remaining / NS_PER_S)
            # Sample the send timestamp after any scheduling or sleep delay.
            now = time.monotonic_ns()
            # Check whether a delayed wakeup has already passed the end of the run.
            if now >= end:
                # Stop without counting or transmitting an out-of-window reading.
                break
            # Number the next reading from one and encode its send timestamp before appending padding.
            packet = HEADER.pack(token.bytes, len(times) + 1, now) + PADDING
            # Send the completed payload to h6 without waiting for an application reply.
            sock.sendto(packet, peer)
            # Record this timestamp only after the local UDP send call succeeds.
            times.append(now)
            # Skip missed slots rather than sending a burst after a scheduling delay.
            # Advance to the first scheduled slot after the observed send time.
            next_send += ((now - next_send) // PERIOD_NS + 1) * PERIOD_NS
    # Publish the sender's evidence once it has left the send loop.
    publish(args.run_dir / "sent.json", {
        # Record the scheduled time bounds and actual sends; list index zero corresponds to sequence one.
        "run": token.hex, "start_ns": start, "end_ns": end, "send_ns": times,
    # Finish the send ledger so h6 can calculate its final capture deadline.
    })
    # Report the actual number of datagrams submitted by h3.
    print(f"Sent {len(times)} sensor datagrams.", flush=True)


# Join the sender's timestamps and the receiver's observations to compute forward delivery.
def reconcile(sender, receiver):
    """Accept unique receipts through the final 100 ms drain, including out-of-order data."""
    # Use h3's actual sends as the denominator for loss and as the sequence lookup table.
    times = sender["send_ns"]
    # Consider missing packets measurable only if h6 provided a complete capture.
    complete = receiver is not None and receiver["complete"]
    # Check available receiver evidence against the identity of the sender's run.
    if receiver is not None and receiver["run"] != sender["run"]:
        # Reject a cross-run comparison before it can affect any measurement.
        raise ValueError("Sender and receiver logs belong to different runs.")

    # Map each accepted sequence number to its first receipt and ordering flags.
    received = {}
    # Remember when a later arrival first exposed a gap for each skipped sequence.
    gap_since = {}
    # Start separate counts for duplicate arrivals, reversed sequence order, and long-lived gaps.
    duplicates = reordered = late_after_gap = 0
    # Start the high-water mark below the first valid sequence number, which is one.
    highest = 0
    # Use the recorded arrival order, or an empty sequence when the receiver file is absent.
    arrivals = receiver["arrivals"] if receiver is not None else ()
    # Examine each observation using its sequence number and both endpoint timestamps.
    for seq, sent_ns, rx_ns in arrivals:
        # Require a real transmitted sequence and an exact match to its recorded send timestamp.
        if not 1 <= seq <= len(times) or times[seq - 1] != sent_ns:
            # Skip observations that cannot be matched to a datagram in the sender's ledger.
            continue
        # Restrict receipts to the interval from their send time through the final drain deadline.
        if rx_ns < sent_ns or rx_ns > sender["end_ns"] + GRACE_NS:
            # Ignore observations outside the allowed receive interval.
            continue
        # Check whether another valid arrival already established delivery for this sequence.
        if seq in received:
            # Count this extra copy as a duplicate.
            duplicates += 1
            # Preserve the first accepted receipt as the unique delivery record.
            continue
        # Identify unseen sequence numbers newly skipped by a higher-numbered arrival.
        for skipped in range(highest + 1, seq):
            # Mark when this gap first became observable at h6.
            gap_since[skipped] = rx_ns
        # Flag an arriving reading if a higher-numbered one was already accepted.
        out_of_order = int(seq < highest)
        # Retrieve the first time this gap was noticed, defaulting to now for an in-order arrival.
        first_gap_ns = gap_since.pop(seq, rx_ns)
        # Flag a gap fill as late when the gap stayed visible longer than 100 ms.
        late = int(rx_ns - first_gap_ns > GRACE_NS)
        # A late unique arrival still proves forward delivery. Count lateness separately.
        # Save the first receipt and its two ordering flags under this sequence number.
        received[seq] = (rx_ns, out_of_order, late)
        # Add one to the late count only for a gap that exceeded the grace interval.
        late_after_gap += late
        # Count a reordering only when this reading arrived below the high-water mark.
        reordered += out_of_order
        # Carry the greatest sequence number seen into the next arrival comparison.
        highest = max(highest, seq)

    # Build one output row per actual transmission, including sends with no matching receipt.
    rows = []
    # Reconstruct h3's one-based sequence numbers from its ordered send ledger.
    for seq, sent_ns in enumerate(times, start=1):
        # Use missing values for receive time and ordering flags when h6 recorded no matching packet.
        rx_ns, out_of_order, late = received.get(seq, (None, None, None))
        # Mark confirmed delivery as zero loss; leave missing packets undecided for an incomplete capture.
        lost = 0 if rx_ns is not None else (1 if complete else None)
        # Pair the per-packet measurements with the column names in their declared order.
        rows.append(dict(zip(FIELDS, (
            # Identify the sensor reading and record its send time in seconds plus both nanosecond timestamps.
            "sensor", sent_ns / NS_PER_S, seq, sent_ns, rx_ns,
            # Leave RTT empty for one-way traffic and attach the forward loss and ordering flags.
            PAYLOAD_BYTES, None, lost, out_of_order, late,
        # Append the finished packet record to the report in send order.
        ))))

    # Use the sender's scheduled duration in seconds as the goodput measurement interval.
    duration_s = (sender["end_ns"] - sender["start_ns"]) / NS_PER_S
    # Subtract distinct accepted deliveries from actual sends only for a complete capture.
    missing = len(times) - len(received) if complete else None
    # Assemble the per-run statistics used by the experiment's analysis.
    summary = {
        # Identify the traffic class and record the monotonic start time and measurement duration.
        "class_id": "sensor", "start_mono_ns": sender["start_ns"], "duration_s": duration_s,
        # Count actual sends and report the distinct receive count only for a completed capture.
        "sent": len(times), "received": len(received) if complete else None,
        # Express confirmed missing packets as a percentage of actual sends when a denominator exists.
        "lost": missing, "loss_pct": 100 * missing / len(times) if complete and times else None,
        # Report duplicate and reordered packet counts only when the receive ledger is complete.
        "duplicates": duplicates if complete else None, "reordered": reordered if complete else None,
        # Convert unique delivered payload bytes to megabits per second over the sending interval.
        "goodput_mbps": len(received) * PAYLOAD_BYTES * 8 / duration_s / 1e6 if complete else None,
        # Report how many unique deliveries filled gaps that had persisted for more than 100 ms.
        "late_after_gap": late_after_gap if complete else None,
        # Export the grace duration in milliseconds and the flag used to judge the evidence.
        "reorder_grace_ms": GRACE_NS // 1_000_000, "receiver_complete": bool(complete),
    # Finish the summary record with the capture settings alongside its measurements.
    }
    # Return both the detailed packet rows and the overall sensor statistics.
    return rows, summary


# Generate the requested packet log and the machine-readable summary from the two ledgers.
def summarize(args):
    # Load h3's actual transmissions as the starting point for every report.
    sent = read_json(args.run_dir / "sent.json")
    # Locate the matching h6 ledger in the same run directory.
    path = args.run_dir / "receipts.json"
    # Reconcile the sender with the receiver if its ledger has already been published.
    rows, result = reconcile(sent, read_json(path) if path.exists() else None)
    # Choose the packet-level report filename from the selected output format.
    log = args.run_dir / f"sensor.{args.format}"
    # An incomplete capture may be summarized provisionally and then summarized again.
    # Publish the report atomically so a reader sees only a complete version.
    with output_file(log) as stream:
        # Use a tabular packet log when CSV output was requested.
        if args.format == "csv":
            # Give the CSV writer the shared column names in their defined order.
            writer = csv.DictWriter(stream, fieldnames=FIELDS)
            # Write the column header before the sensor measurements.
            writer.writeheader()
            # Write one CSV record for every actual send.
            writer.writerows(rows)
        # Use the JSON Lines packet format for the other supported selection.
        else:
            # Serialize each packet separately so downstream tools can read one record at a time.
            for row in rows:
                # Write a compact JSON object followed by a newline to delimit this packet's record.
                stream.write(json.dumps(row, separators=(",", ":")) + "\n")
    # Publish run-level statistics separately from the packet-level log.
    publish(args.run_dir / "summary.json", result)
    # Display the same summary in a human-readable form for the operator.
    print(json.dumps(result, indent=2))
    # Return a nonzero status when the available receiver evidence is still incomplete.
    return 0 if result["receiver_complete"] else 2


# Dispatch the command-line invocation to the receiver, sender, or report generator.
def main():
    # Use the module's description as the introduction to the command's help text.
    parser = argparse.ArgumentParser(description=__doc__)
    # Require the caller to select one workload role.
    roles = parser.add_subparsers(dest="role", required=True)
    # Define the receiver role that normally runs on Mininet host h6 first.
    server = roles.add_parser("server", help="Start h6 first, with a new run directory.")
    # Define the sender role that normally runs on h3 after the receiver signals readiness.
    client = roles.add_parser("client", help="Send h3 readings to the active receiver.")
    # Define the offline report role that combines the endpoint logs.
    report = roles.add_parser("summarize", help="Join both ledgers and write packet and summary files.")
    # Give all three roles the shared evidence-directory option.
    for role in (server, client, report):
        # Parse the required evidence directory as a filesystem path.
        role.add_argument("--run-dir", type=Path, required=True)
    # Set opposite local and peer addresses for h6's receiver and h3's sender.
    for role, local, peer in ((server, "10.0.0.6", "10.0.0.3"), (client, "10.0.0.3", "10.0.0.6")):
        # Allow the caller to override the IPv4 address used for the local socket.
        role.add_argument("--bind", default=local)
        # Allow the caller to override the expected sender or intended receiver address.
        role.add_argument("--peer", default=peer)
        # Use UDP service port 5003 by default for both endpoint roles.
        role.add_argument("--port", type=int, default=5003)
    # Bound the receiver's waiting time, including startup and final packet drain.
    server.add_argument("--max-seconds", type=float, default=180, help="Maximum capture duration.")
    # Set the client's scheduled sending interval, defaulting to the 70-second steady run.
    client.add_argument("--duration", type=float, default=70, help="Sending duration in seconds.")
    # Offer CSV or JSON Lines for packet records while keeping the summary in JSON.
    report.add_argument("--format", choices=("csv", "jsonl"), default="csv")
    # Parse the selected role and its options before starting any network activity.
    args = parser.parse_args()
    # Dispatch the file-only reporting path before accessing endpoint-specific arguments.
    if args.role == "summarize":
        # Return the reporting result, including its incomplete-capture status when applicable.
        return summarize(args)
    # Select the relevant duration limit for the requested endpoint.
    seconds = args.max_seconds if args.role == "server" else args.duration
    # Validate the duration and UDP port before setting a timer or opening a socket.
    if not math.isfinite(seconds) or seconds < 1 / NS_PER_S or not 1 <= args.port <= 65535:
        # Show the accepted duration and port ranges in the command-line error.
        parser.error("Specify a positive duration of at least 1 ns and a port from 1 to 65535.")
    # Choose the receiving endpoint when the server role is selected.
    if args.role == "server":
        # Capture readings at the configured sensor receiver until the run ends.
        receive(args)
    # Use the remaining endpoint role to generate sensor traffic.
    else:
        # Transmit this run's sequence of sensor readings to its configured receiver.
        send(args)
    # Report normal completion after the endpoint has finished.
    return 0


# Start the command-line workflow only when Python executes this module as a script.
if __name__ == "__main__":
    # Handle predictable command-line and workload failures at the process boundary.
    try:
        # Return the selected role's exit status to the calling shell or experiment harness.
        sys.exit(main())
    # Catch socket, filesystem, capture-state, and value errors for a concise diagnostic.
    except (OSError, RuntimeError, ValueError) as error:
        # Exit unsuccessfully with the sensor-specific message so the harness can identify the failure.
        sys.exit(f"Sensor workload error: {error}")
