#!/usr/bin/env python3
"""Measure four pinned UDP paths and relay their rolling metrics from the VM namespace."""

# Define the command-line arguments for the sender, receiver and relay.
import argparse
# Export the final record for each probe as a CSV row.
import csv
# Exchange measurements, acknowledgments and run markers as JSON.
import json
# Compute the nearest-rank percentile and validate finite durations.
import math
# Wait for whichever branch socket can deliver a datagram next.
import select
# Use IPv4 UDP sockets for the branch probes and their echoes.
import socket
# Define one binary header format for all four paths.
import struct
# Report command-line failures through the process exit status.
import sys
# Timestamp sends and arrivals on the VM's monotonic clock.
import time
# Publish measured branch conditions to the controller over HTTP.
import urllib.request
# Give each receiver session its own run identifier.
import uuid
# Keep recent echoes in arrival order for the rolling RTT calculation.
from collections import deque
# Close every branch socket and evidence stream when its role exits.
from contextlib import ExitStack
# Define a small record for the timestamps of one probe.
from dataclasses import dataclass
# Build evidence and configuration paths relative to the run or repository.
from pathlib import Path


# Locate the repository root from the workload file's location.
ROOT = Path(__file__).resolve().parents[1]
# Use nanoseconds throughout the packet timing calculations.
SECOND = 1_000_000_000
# Allow 250 ms for outstanding deliveries before evaluating forward loss.
LOSS_HOLDBACK = 250_000_000
# Give trailing probes up to two seconds to arrive at h4.
RECEIPT_WAIT = 2 * SECOND
# Measure forward loss across five seconds of eligible sends.
LOSS_WINDOW = 5 * SECOND
# Include the receiver drain allowance and the next one-second report.
# Reserve eight seconds before timed probing when calibration is enabled.
CALIBRATION_TIME = LOSS_WINDOW + RECEIPT_WAIT + SECOND
# Put a 16-byte run ID, sequence number and send time on the wire in network byte order.
HEADER = struct.Struct("!16sQQ")
# Pad each UDP payload to exactly 64 bytes, including its header.
PADDING = bytes(64 - HEADER.size)
# List the common packet-log columns before the branch-specific fields.
FIELDS = ("class_id", "mono_ts", "seq", "send_mono_ns", "recv_mono_ns", "payload_bytes",
          # Separate a missing echo at h1 from a missing forward delivery at h4.
          "rtt_ms", "lost", "branch_id", "forward_lost", "forward_recv_mono_ns")


# Generate the initializer for the per-probe timestamp record.
@dataclass
# Keep the send and the two independent observations together.
class Probe:
    # Record when h1 sent this sequence number, in monotonic nanoseconds.
    sent: int
    # Leave the return timestamp unknown until the matching echo reaches h1.
    echo: int | None = None
    # Fill the forward arrival timestamp from h4's ledger when available.
    received: int | None = None


# Publish a complete JSON marker that another process can safely read.
def write_json(path, data):
    # Place the temporary file beside its destination for an atomic rename.
    temp = path.with_suffix(".tmp")
    # Serialize strict JSON before making the marker visible under its final name.
    temp.write_text(json.dumps(data, allow_nan=False), encoding="utf-8")
    # Replace the destination only after writing the complete payload.
    temp.replace(path)


# Append one compact record to a JSON Lines evidence stream.
def line(stream, value):
    # Terminate each object with a newline so readers can recognize a complete record.
    stream.write(json.dumps(value, separators=(",", ":"), allow_nan=False) + "\n")


# Read newly completed records without consuming an unfinished last line.
def new_lines(stream):
    """Tail complete JSON lines; a partially written last record can be retried."""
    # Continue from the reader's current offset until the writer runs out of complete lines.
    while True:
        # Save the start offset in case this record is still being written.
        pos = stream.tell()
        # Read through the newline or the current end of the file.
        row = stream.readline()
        # Treat an empty read or an unterminated row as pending.
        if not row.endswith("\n"):
            # Rewind so the next poll will see the entire record.
            stream.seek(pos)
            # Let the caller poll again after the writer has flushed more data.
            return
        # Decode one complete record and leave the stream ready for the next.
        yield json.loads(row)


# Receive branch probes on h4, log forward arrivals and echo accepted packets.
def server(args, branches):
    # Use the run directory shared by the three probe roles.
    folder = args.run_dir
    # Generate a fresh ID so packets from other runs can be discarded.
    run = uuid.uuid4()
    # Tie the lifetime of the receiver's sockets and ledger to this session.
    with ExitStack() as stack:
        # Map each listening socket to the branch selected by its UDP port.
        sockets = {}
        # Read one listening port from each configured branch.
        for branch, spec in branches.items():
            # Create a managed IPv4 datagram socket for this branch.
            sock = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
            # Listen at h4's address and the destination port pinned to this path.
            sock.bind((args.bind, spec["udp_port"]))
            # Preserve the branch label for use when this socket becomes readable.
            sockets[sock] = branch
        # Refuse to mix the new run with an existing evidence directory.
        folder.mkdir(parents=True, exist_ok=False)
        # Open a fresh ledger for h4's arrival records and progress markers.
        ledger = stack.enter_context((folder / "h4-arrivals.jsonl").open("x", encoding="utf-8"))
        # Publish the run ID only after the sockets and ledger are ready.
        write_json(folder / "ready.json", {"run": run.hex})
        # Signal readiness immediately to the process that started the receiver.
        print("READY", flush=True)
        # Capture the monotonic time used to set the initial deadlines.
        now = time.monotonic_ns()
        # Bound the server lifetime even if the client never announces completion.
        stop = now + round(args.max_seconds * SECOND)
        # Schedule the first check of the receive queues immediately.
        next_heartbeat = now
        # Watch for the sender's marker giving the end of transmission.
        done = folder / "sent-done.json"
        # Track whether the sender's full drain period fits within the server deadline.
        draining = False
        # Read the clock on each iteration and stop at the current deadline.
        while (now := time.monotonic_ns()) < stop:
            # Check receiver progress on the heartbeat schedule.
            if now >= next_heartbeat:
                # A watermark certifies that h4 has drained the datagrams already
                # queued for its application. A descheduled reader can have a backlog.
                # Poll all branch receive queues without waiting.
                queued = select.select(list(sockets), [], [], 0)[0]
                # Certify progress only when every branch socket is empty at this poll.
                if not queued:
                    # Record the time up to which h4 has checked for queued arrivals.
                    line(ledger, ["heartbeat", now])
                # Make new arrival and heartbeat records visible to the sender.
                ledger.flush()
                # Recheck a backlog in 2 ms, or schedule the next idle heartbeat in 50 ms.
                next_heartbeat = now + (2_000_000 if queued else 50_000_000)
                # Once the sender finishes, calculate how long the receiver should keep listening.
                if not draining and done.exists():
                    # Allow two seconds after the sender's recorded end for delayed packets.
                    end = json.loads(done.read_text())["end_ns"] + RECEIPT_WAIT
                    # Mark the drain as achievable only if it fits within the allowed runtime.
                    draining = end <= stop
                    # Shorten the session to the earlier of the drain end and original deadline.
                    stop = min(stop, end)
            # Wait no longer than the next heartbeat or the end of reception.
            timeout = max(0, min(stop, next_heartbeat) - now) / SECOND
            # Collect the sockets with pending datagrams before that deadline.
            readable, _, _ = select.select(list(sockets), [], [], timeout)
            # Service one datagram from each socket that reported readiness.
            for sock in readable:
                # Read one extra byte so oversized UDP payloads can be rejected.
                data, peer = sock.recvfrom(65)
                # Timestamp the receive call on h4's monotonic clock.
                arrived = time.monotonic_ns()
                # Require a 64-byte probe from the configured sender address.
                if len(data) != 64 or peer[0] != args.peer:
                    # Ignore unrelated datagrams without echoing or recording them.
                    continue
                # Decode the run ID, per-branch sequence number and original send timestamp.
                token, seq, sent = HEADER.unpack_from(data)
                # Check session ownership, a nonzero sequence number and the expected padding.
                if token != run.bytes or not seq or data[HEADER.size:] != PADDING:
                    # Discard invalid probes before they can enter the forward-delivery ledger.
                    continue
                # Log this forward arrival before attempting the reverse trip.
                line(ledger, [sockets[sock], seq, sent, arrived])
                # Return the original payload to the sender's IP address and source port.
                sock.sendto(data, peer)
        # Capture the time of the final check on pending deliveries.
        checked = time.monotonic_ns()
        # Check whether any socket still has unread datagrams at shutdown.
        if select.select(list(sockets), [], [], 0)[0]:
            # Mark the ledger incomplete when a receive backlog remains.
            draining = False
        # An empty set of queues allows one last progress marker.
        else:
            # Publish the final observation time to readers of the ledger.
            line(ledger, ["heartbeat", checked])
        # Flush all evidence before announcing that h4 has finished.
        ledger.flush()
        # Record whether the sender's drain interval finished with empty queues.
        write_json(folder / "h4-done.json", {"complete": draining})
        # Surface incomplete capture even though partial evidence has been saved.
        if not draining:
            # Report that missing arrivals cannot be classified reliably for this run.
            raise RuntimeError("Probe capture ended before the sender and receive queue finished.")


# Merge newly logged forward arrivals into the sender's per-branch history.
def ingest(stream, records, watermark):
    # Process only complete records appended since the previous read.
    for event in new_lines(stream):
        # Recognize an h4 progress marker separately from a packet arrival.
        if event[0] == "heartbeat":
            # Advance the reader's knowledge of when h4 last observed empty queues.
            watermark = event[1]
            # Skip packet matching for this control record.
            continue
        # Unpack the identity and both timestamps of a forward delivery.
        branch, seq, sent, arrival = event
        # Select the send history for the branch on which h4 received the probe.
        history = records[branch]
        # Accept only sequence numbers that refer to a recorded transmission.
        if 0 < seq <= len(history):
            # Convert the one-based sequence number to its zero-based history entry.
            sample = history[seq - 1]
            # Match the send time, exclude duplicate receipts and reject backward timestamps.
            if sample.sent == sent and sample.received is None and sent <= arrival:
                # Store the first valid delivery timestamp reported by h4.
                sample.received = arrival
    # Return the latest observed receiver progress for the loss calculation.
    return watermark


# Summarize the recent echo and forward-delivery evidence for one branch.
def window(branch, spec, history, now, watermark, echoes):
    """Report h1 RTTs by echo time and forward delivery by mature send time."""
    # Expire echoes at or before the beginning of the two-second RTT interval.
    while echoes and echoes[0].echo <= now - 2 * SECOND:
        # Remove the oldest echo first because the queue is ordered by arrival.
        echoes.popleft()
    # Convert the round trips to milliseconds and sort them for percentile lookup.
    rtts = sorted((s.echo - s.sent) / 1e6 for s in echoes)
    # Initialize the forward-loss denominator and count of missing deliveries.
    sent = missing = 0
    # A later sequence confirms progress on this path. Leave its unknown tail
    # pending for up to two seconds so that a paused receiver does not report
    # queued packets as lost. With fresh heartbeats a silent path still reaches 100% loss.
    # Find the newest send on this path whose forward arrival is already known.
    progress = next((s.sent for s in reversed(history) if s.received is not None), 0)
    # Bound the observation time by both the sender's clock and h4's watermark.
    observed = min(now, watermark)
    # Place the window end behind the holdback and any still-ambiguous delivery tail.
    upper = min(observed - LOSS_HOLDBACK, max(progress, observed - RECEIPT_WAIT))
    # Count eligible samples over the five seconds preceding that window end.
    lower = upper - LOSS_WINDOW
    # Inspect sent probes from newest to oldest to skip older history quickly.
    for sample in reversed(history):
        # Stop at a sample on or before the open lower boundary.
        if sample.sent <= lower:
            # All remaining records are older and fall outside the window.
            break
        # Include sends on or before the upper boundary.
        if sample.sent <= upper:
            # Count this eligible transmission in the forward-loss denominator.
            sent += 1
            # Count it as missing when h4 has not recorded a matching arrival.
            missing += sample.received is None
    # Require a watermark no more than 500 ms old and a nonempty send window.
    known = watermark > 0 and 0 <= now - watermark <= SECOND // 2 and sent > 0
    # Identify the branch, configured switches and report time for this observation.
    return {"branch_id": branch, "nodes": spec["nodes"], "mono_ts": now / SECOND,
            # Give the echo count and nearest-rank p95 RTT, or no percentile without echoes.
            "samples": len(rtts), "p95_rtt_ms": rtts[math.ceil(0.95 * len(rtts)) - 1] if rtts else None,
            # Report forward loss only when valid, together with the number of eligible sends.
            "loss_pct": 100 * missing / sent if known else None, "forward_samples": sent,
            # Expose the loss window's end in seconds when the measurement is known.
            "forward_window_end_s": upper / SECOND if known else None,
            # Mark the interval complete only when the send history covers its full span.
            "forward_window_complete": known and history[0].sent <= lower}


# Write the final per-packet evidence after merging h4's last arrivals.
def save_packets(folder, records, complete):
    # Produce a separate trace for each probed path.
    for branch, history in records.items():
        # Create a new branch CSV without overwriting any earlier packet evidence.
        with (folder / f"probes_{branch}.csv").open("x", newline="", encoding="utf-8") as out:
            # Write CSV fields using the standard writer's quoting and newline rules.
            writer = csv.writer(out)
            # Emit the same column names and order for every branch file.
            writer.writerow(FIELDS)
            # Recover each one-based wire sequence number from the history order.
            for seq, sample in enumerate(history, start=1):
                # Compute RTT from h1's send and echo times when a reply was received.
                rtt = (sample.echo - sample.sent) / 1e6 if sample.echo is not None else None
                # Distinguish delivery, confirmed loss after a complete capture and unknown delivery.
                forward_loss = 0 if sample.received is not None else (1 if complete else None)
                # Write the class, send time, packet identity, echo time and payload length.
                writer.writerow(("probe", sample.sent / SECOND, seq, sample.sent, sample.echo, 64,
                                 # Append RTT, missing-echo flag, branch and independent forward-delivery evidence.
                                 rtt, int(sample.echo is None), branch, forward_loss, sample.received))


# Allocate the sender sockets for one phase of probing.
def open_probe_sockets(stack, branches, bind, peer):
    # Associate each outgoing socket with its branch and expected return endpoint.
    sockets = {}
    # Get each branch's pinned destination port from the configuration.
    for branch, spec in branches.items():
        # Register one IPv4 UDP socket with the caller's cleanup stack.
        sock = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
        # Use the specified sender address and let the kernel choose a source port.
        sock.bind((bind, 0))
        # Pair this source socket with the relevant branch and h4's destination port.
        sockets[sock] = (branch, (peer, spec["udp_port"]))
    # Return the complete socket map for sending and matching echoes.
    return sockets


# Send the branch probes from h1 and assemble evidence from both endpoints.
def client(args, branches):
    # Locate the receiver's markers and all files belonging to this probe run.
    folder = args.run_dir
    # Decode h4's published run ID to the bytes required by the probe header.
    run = bytes.fromhex(json.loads((folder / "ready.json").read_text())["run"])
    # Keep a complete ordered transmission history for each branch.
    records = {branch: [] for branch in branches}
    # Maintain a separate queue of recent successful echoes for each RTT window.
    echoes = {branch: deque() for branch in branches}
    # Convert the requested per-branch packet rate to a pacing interval in nanoseconds.
    period = round(SECOND / args.pps)
    # Manage the sender's evidence streams and both groups of sockets together.
    with ExitStack() as stack:
        # Create a fresh log for the per-branch rolling measurements.
        reports = stack.enter_context((folder / "windows.jsonl").open("x", encoding="utf-8"))
        # Follow the h4 ledger independently of the echoed packets arriving at h1.
        arrivals = stack.enter_context((folder / "h4-arrivals.jsonl").open(encoding="utf-8"))
        # Open the socket group used for the timed measurement.
        timed = open_probe_sockets(stack, branches, args.bind, args.peer)
        # Allocate separate source ports for the optional calibration phase.
        calibration = open_probe_sockets(stack, branches, args.bind, args.peer) if args.calibrate else {}
        # Begin on the calibration sockets when present, otherwise on the timed sockets.
        active = calibration or timed
        # Only one group sends at a time. Keep both groups open for late echoes.
        # Monitor both socket groups so echoes can still arrive after the phase changes.
        sockets = {**calibration, **timed}
        # Set the first send deadline to the start of this client session.
        start = next_send = time.monotonic_ns()
        # Publish the client clock reference for the process coordinating the experiment.
        write_json(folder / "client-start.json", {"start_mono_ns": start})
        # Schedule the switch to timed source ports when calibration ends.
        handoff = start + (CALIBRATION_TIME if calibration else 0)
        # Set the initial send deadline to include the requested timed duration.
        end = handoff + round(args.duration * SECOND)
        # Schedule the first rolling report one second after client startup.
        next_report = start + SECOND
        # Start without assuming that h4 has drained any receive queues.
        watermark = 0
        # Track whether the sender has already published its end marker.
        notified = False
        # Drive sends, echo collection and rolling reports from a single event loop.
        while True:
            # Read the current clock before evaluating each deadline.
            now = time.monotonic_ns()
            # Check for an external stop request when a report becomes due and sending is ongoing.
            if not notified and now >= next_report and (folder / "stop.request").exists():
                # Honor the stop request without extending a deadline that has already passed.
                end = min(end, now)
            # Announce the end of sending exactly once after reaching its deadline.
            if now >= end and not notified:
                # Tell h4 which end timestamp to use when calculating its receive grace period.
                write_json(folder / "sent-done.json", {"end_ns": end})
                # Prevent further publication of the transmission-end marker.
                notified = True
            # Generate due reports whose scheduled time falls within the sending interval.
            if now >= next_report and next_report <= end:
                # Ingest new h4 records before classifying forward loss in these windows.
                watermark = ingest(arrivals, records, watermark)
                # Timestamp the batch after ingesting the available forward evidence.
                now = time.monotonic_ns()
                # Take a measurement for every configured branch using the same report time.
                for branch, spec in branches.items():
                    # Append the branch's rolling RTT and forward-loss summary to the shared log.
                    line(reports, window(branch, spec, records[branch], now, watermark, echoes[branch]))
                # Make the whole batch visible to the relay before scheduling the next report.
                reports.flush()
                # Advance to the next future report slot without emitting a burst of overdue batches.
                next_report += ((now - next_report) // SECOND + 1) * SECOND
            # Stop collecting echoes once the two-second post-send interval has expired.
            if now >= end + RECEIPT_WAIT:
                # Continue with final synchronization against the h4 receipt ledger.
                break
            # Transmit a round only after its scheduled time and before the sending deadline.
            if next_send <= now < end:
                # Detect the first send slot at or beyond the end of calibration.
                switching = active is calibration and now >= handoff
                # Prepare the timed phase at this boundary before sending its first probes.
                if switching:
                    # Direct subsequent outbound probes to the dedicated timed sockets.
                    active = timed
                    # Record the first timed sequence number separately for each branch.
                    first_seq = {b: len(records[b]) + 1 for b in branches}
                    # Set an initial deadline relative to this actual handoff iteration.
                    end = now + round(args.duration * SECOND)
                # Send one datagram from each active branch socket during this pacing round.
                for sock, (branch, peer) in active.items():
                    # Timestamp each individual send rather than sharing one time across branches.
                    sent = time.monotonic_ns()
                    # Check that time remains after visiting the previous sockets in this round.
                    if sent >= end:
                        # Stop this round before sending any packet beyond the deadline.
                        break
                    # Select the sequence history used to number this branch's probes.
                    history = records[branch]
                    # Send the run ID, next sequence and timestamp with padding to the pinned port.
                    sock.sendto(HEADER.pack(run, len(history) + 1, sent) + PADDING, peer)
                    # Record the transmission once the socket send has returned successfully.
                    history.append(Probe(sent))
                # Publish the phase boundary after the first timed sends have been recorded.
                if switching:
                    # Choose the earliest actual timed send across all four branches.
                    first = min(records[b][seq - 1].sent for b, seq in first_seq.items())
                    # Write the phase-transition evidence to an atomically published marker.
                    write_json(folder / "timed-start.json", {
                        # Store the first timed timestamp and per-branch packet boundaries.
                        "start_mono_ns": first, "first_seq": first_seq,
                        # Save the earliest calibration send for measuring the true warm-up duration.
                        "calibration_start_mono_ns": min(records[b][0].sent for b in branches),
                        # Record the local UDP ports that identify calibration traffic in packet captures.
                        "calibration_source_ports": {b: s.getsockname()[1] for s, (b, _) in calibration.items()},
                        # Record the source ports used for the separate timed probe streams.
                        "timed_source_ports": {b: s.getsockname()[1] for s, (b, _) in timed.items()},
                    # Finish publishing the mapping between phases, sequence numbers and source ports.
                    })
                    # Anchor the timed duration to the earliest recorded timed transmission.
                    end = first + round(args.duration * SECOND)
                # Skip missed pacing slots so a delayed sender never replays a backlog of sends.
                next_send += ((time.monotonic_ns() - next_send) // period + 1) * period
            # Start with the final echo-collection deadline as the latest permissible wake-up.
            wake_at = end + RECEIPT_WAIT
            # Consider the next send only while transmissions remain scheduled.
            if next_send < end and now < end:
                # Wake early enough to transmit the next paced round.
                wake_at = min(wake_at, next_send)
            # Include the next report deadline if that report is still scheduled.
            if next_report <= end:
                # Avoid blocking on echoes past the time to produce another report.
                wake_at = min(wake_at, next_report)
            # Include the end-of-sending deadline until its marker has been written.
            if not notified:
                # Wake in time to tell h4 when sending has ended.
                wake_at = min(wake_at, end)
            # Convert the nearest deadline to nonnegative seconds for the socket wait.
            timeout = max(0, wake_at - time.monotonic_ns()) / SECOND
            # Wait for echoes on either phase's sockets or for the next scheduled action.
            readable, _, _ = select.select(list(sockets), [], [], timeout)
            # Drain one available echo from each ready socket.
            for sock in readable:
                # Preserve the source endpoint and read an extra byte to detect oversize echoes.
                data, source = sock.recvfrom(65)
                # Capture the local receive timestamp before decoding the packet.
                arrived = time.monotonic_ns()
                # Look up the branch and expected h4 endpoint for this receiving socket.
                branch, peer = sockets[sock]
                # Verify the responder address and port, payload length and zero padding.
                if source != peer or len(data) != 64 or data[HEADER.size:] != PADDING:
                    # Leave the measurement history untouched when the datagram fails validation.
                    continue
                # Unpack the probe identity echoed back in the UDP payload.
                token, seq, sent = HEADER.unpack_from(data)
                # Accept only this run's ID and a sequence that h1 actually sent on this branch.
                if token == run and 0 < seq <= len(records[branch]):
                    # Retrieve the candidate transmission corresponding to this echoed sequence.
                    sample = records[branch][seq - 1]
                    # Check the timestamp, exclude duplicate echoes and require nonnegative RTT.
                    if sample.sent == sent and sample.echo is None and arrived >= sent:
                        # Store the arrival at h1 as the end of this packet's round trip.
                        sample.echo = arrived
                        # Include this matched echo in the branch's rolling RTT samples.
                        echoes[branch].append(sample)
        # Locate h4's marker that records whether forward capture completed.
        end_path = folder / "h4-done.json"
        # Allow up to two additional seconds for h4 to publish its final state.
        wait_until = time.monotonic() + 2
        # Poll until the completion marker appears or the final wait expires.
        while not end_path.exists() and time.monotonic() < wait_until:
            # Yield between checks so the receiver can finish writing its evidence.
            time.sleep(0.02)
        # Treat missing or explicitly incomplete receiver evidence as incomplete capture.
        complete = end_path.exists() and json.loads(end_path.read_text())["complete"]
        # Merge the last available receiver entries before closing the evidence streams.
        ingest(arrivals, records, watermark)
    # Write packet-level CSVs retaining unknown forward outcomes when necessary.
    save_packets(folder, records, complete)
    # Publish the client start and end markers for this finished run.
    write_json(folder / "finished.json", {"start_mono_ns": start, "end_mono_ns": end,
                                         # Include the h4 completeness flag and configured send rate per path.
                                         "h4_complete": complete, "pps_per_branch": args.pps})
    # Propagate the incomplete status after preserving the partial packet evidence.
    if not complete:
        # Report that missing receiver observations cannot be called forward losses.
        raise RuntimeError("Missing complete h4 evidence. Unobserved forward deliveries are unknown.")


# Relay usable branch measurements to the controller and log its acknowledgments.
def relay(args, base_url):
    """POST from the VM's network namespace, where 127.0.0.1 reaches the controller."""
    # Follow the evidence directory shared with the probe sender.
    folder = args.run_dir
    # Limit how long the relay waits for records and completion.
    until = time.monotonic() + args.max_seconds
    # Read the rolling window log produced by h1.
    source = folder / "windows.jsonl"
    # Allow the sender time to create the window log before opening it.
    while not source.exists() and time.monotonic() < until:
        # Sleep briefly between startup checks instead of spinning.
        time.sleep(0.05)
    # Use the supplied or configured base URL to reach the probe-metrics endpoint.
    url = (args.url or base_url).rstrip("/") + "/probe-metrics"
    # Leave the timed-phase boundary unknown until the sender publishes it.
    timed_start = None
    # Locate the marker that separates calibration from timed probe traffic.
    marker = folder / "timed-start.json"
    # Follow rolling records and create a separate audit log for relay decisions.
    with source.open(encoding="utf-8") as rows, (folder / "posts.jsonl").open("x", encoding="utf-8") as log:
        # Keep publishing until the sender finishes or the relay deadline expires.
        while time.monotonic() < until:
            # Check completion before draining this batch so final rows are still processed.
            finished = (folder / "finished.json").exists()
            # Consume new complete observations in the sender's original order.
            for row in new_lines(rows):
                # Identify this submission attempt by branch and monotonic observation time.
                posted = {"branch_id": row["branch_id"], "mono_ts": row["mono_ts"]}
                # The sender writes this marker atomically when it sends the first timed probe.
                # Read the phase boundary once when filtering calibration and the marker is available.
                if args.after_calibration and timed_start is None and marker.is_file():
                    # Convert the first timed send to seconds to compare it with window timestamps.
                    timed_start = json.loads(marker.read_text(encoding="utf-8"))["start_mono_ns"] / SECOND
                # With phase filtering enabled, exclude windows predating that first timed send.
                if args.after_calibration and (timed_start is None or row["mono_ts"] < timed_start):
                    # Record why the calibration sample was withheld from the controller.
                    posted["reason"] = "Calibration observation before the first timed probe."
                # Enforce complete loss windows when requested by the experiment runner.
                elif args.full_windows and not row.get("forward_window_complete"):
                    # Preserve the reason an immature loss window was skipped.
                    posted["reason"] = "The receiver has not observed a complete five-second loss window."
                # Skip unknown forward loss and reports more than two seconds old.
                elif row["loss_pct"] is None or time.monotonic() - row["mono_ts"] > 2:
                    # Explain the missing or stale evidence in the relay log.
                    posted["reason"] = "Missing forward evidence or stale window."
                # Submit a window only after the enabled eligibility checks have passed.
                else:
                    # Select the branch identity, path and metrics accepted by the controller API.
                    keys = ("branch_id", "nodes", "p95_rtt_ms", "loss_pct", "samples", "mono_ts")
                    # Encode these fields as strict JSON bytes for the HTTP request.
                    payload = json.dumps({k: row[k] for k in keys}, allow_nan=False).encode()
                    # Construct the JSON POST to the probe-metrics endpoint.
                    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
                    # Isolate request and response errors so the next branch can still be relayed.
                    try:
                        # Allow one second for the controller request and close its response after reading.
                        with urllib.request.urlopen(req, timeout=1.0) as response:
                            # Keep the HTTP status separately from the application's acknowledgment.
                            posted["status"] = response.status
                            # Decode the controller's receipt for this submitted observation.
                            receipt = json.load(response)
                            # First require a JSON object with an explicit positive acceptance flag.
                            posted["accepted"] = (isinstance(receipt, dict) and receipt.get("accepted") is True
                                                  # Match the receipt to the branch that generated this window.
                                                  and receipt.get("branch_id") == row["branch_id"]
                                                  # Verify that the controller acknowledged the same switch sequence.
                                                  and receipt.get("nodes") == row["nodes"]
                                                  # Match the observation time to distinguish this window from another on that path.
                                                  and receipt.get("mono_ts") == row["mono_ts"])
                            # Detect a response that did not acknowledge this specific sample.
                            if not posted["accepted"]:
                                # Save an explanation alongside the unsuccessful acknowledgment.
                                posted["reason"] = "The response did not acknowledge this branch and sample."
                    # Handle connection problems and invalid response data within this attempt.
                    except (OSError, ValueError) as error:
                        # Record the actual error text for later diagnosis.
                        posted["reason"] = str(error)
                # Log every submitted or skipped observation with its outcome.
                line(log, posted)
            # Flush the attempts from this batch for live inspection.
            log.flush()
            # After sender completion, stop once the final available rows have been handled.
            if finished:
                # Exit without waiting for the relay deadline after a complete run.
                return
            # Allow the writer to append more observations before the next poll.
            time.sleep(0.05)
    # Report a timeout if the relay never observed the sender's finish marker.
    raise RuntimeError("The probe relay reached its timeout.")


# Configure and dispatch the receiver, sender or controller-relay role.
def main():
    # Show the module's probe description in command-line help.
    parser = argparse.ArgumentParser(description=__doc__)
    # Require the caller to select a probe role.
    roles = parser.add_subparsers(dest="role", required=True)
    # Create independent command-line parsers for receiving, sending and publishing.
    rx, tx, publisher = [roles.add_parser(name) for name in ("server", "client", "relay")]
    # Give every role the same run-directory and policy-configuration options.
    for role in (rx, tx, publisher):
        # Require a common evidence path that all three processes can access.
        role.add_argument("--run-dir", required=True, type=Path)
        # Default to the project policy file for probe branches and the REST address.
        role.add_argument("--config", type=Path, default=ROOT / "config/policies.json")
    # Assign h4 as the receiver and h1 as the sender with reciprocal peer defaults.
    for role, local, peer in ((rx, "10.0.0.4", "10.0.0.1"), (tx, "10.0.0.1", "10.0.0.4")):
        # Allow overriding the host address on which the endpoint binds its sockets.
        role.add_argument("--bind", default=local)
        # Allow overriding the endpoint expected at the other end of the probe.
        role.add_argument("--peer", default=peer)
    # Bound the two roles that wait for another process to complete.
    for role in (rx, publisher):
        # Use a 180-second maximum unless the caller supplies a different timeout.
        role.add_argument("--max-seconds", type=int, default=180)
    # Set the length of the client's timed probing interval in seconds.
    tx.add_argument("--duration", type=float, default=90)
    # Enable the optional warm-up phase through a sender flag.
    tx.add_argument("--calibrate", action="store_true",
                    # Describe the eight seconds of probe traffic that precede timed sends.
                    help="Send eight seconds of calibration probes before starting the timed probe streams.")
    # Limit the requested rate to 50 through 100 packets per second on each branch.
    tx.add_argument("--pps", type=int, choices=range(50, 101), metavar="50..100", default=100)
    # Accept an explicit controller URL for relay requests from the VM.
    publisher.add_argument("--url", help="Controller base URL in the root network namespace.")
    # Let the caller require a fully populated forward-loss window.
    publisher.add_argument("--full-windows", action="store_true",
                           # Document the five-second history needed when that filter is enabled.
                           help="Publish only observations with a complete five-second forward-loss interval.")
    # Allow the caller to withhold all calibration measurements from the policy engine.
    publisher.add_argument("--after-calibration", action="store_true",
                           # Explain that local logging continues before the timed publication boundary.
                           help="Start policy reports at the sender's timed-start marker. All windows remain logged.")
    # Resolve the selected role and convert its options to the declared types.
    args = parser.parse_args()
    # Validate the sender's timed duration before calculating any deadlines.
    if hasattr(args, "duration") and (not math.isfinite(args.duration) or args.duration < 1):
        # Reject nonfinite values and runs shorter than one second.
        parser.error("--duration must be finite and at least one second")
    # Load the branch definitions and controller endpoint from the supplied configuration.
    cfg = json.loads(args.config.read_text())
    # Select REST publication when the caller requested the relay role.
    if args.role == "relay":
        # Run the relay using the controller URL as its default destination.
        return relay(args, cfg["controller_rest_url"])
    # Dispatch the socket endpoint with the configured mapping of branches to ports.
    (server if args.role == "server" else client)(args, cfg["probe_branches"])


# Run the command-line dispatcher only when the file is executed as a script.
if __name__ == "__main__":
    # Turn expected probe failures into a concise message for the runner.
    try:
        # Execute the selected role with its validated arguments and configuration.
        main()
    # Catch I/O, runtime, data-format and missing-key errors at the CLI boundary.
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        # Exit unsuccessfully with the probe-specific diagnostic.
        sys.exit(f"Probe workload error: {error}")
