#!/usr/bin/env python3
"""Measure application RTT with a paced UDP echo workload between h1 and h4."""

# Parse the server and client options used by the experiment runner.
import argparse
# Write one CSV row per request when the chosen log ends in .csv.
import csv
# Encode JSON Lines packet records and the summaries printed during a run.
import json
# Use ceiling for nearest-rank percentiles and reject non-finite CLI values.
import math
# Wait for an echo while respecting the next send or reporting deadline.
import select
# Open the IPv4 UDP sockets used by both endpoints.
import socket
# Pack the sequence number and send timestamp into each request.
import struct
# Report the workload's exit status to the calling script.
import sys
# Use the client machine's monotonic clock for pacing and RTT.
import time
# Represent each sent request and its optional reply as a small data object.
from dataclasses import dataclass
# Treat the packet log argument as a filesystem path.
from pathlib import Path


# Convert clock readings between integer nanoseconds and seconds.
NS_PER_S = 1_000_000_000
# Convert RTTs and echo timeouts between nanoseconds and milliseconds.
NS_PER_MS = 1_000_000
# Schedule one request every 2 ms, or 500 requests per second.
INTERVAL_NS = 2 * NS_PER_MS
# Send 250 application bytes per request, including the measurement header.
PAYLOAD_BYTES = 250
# Encode two 64-bit unsigned integers in network byte order so the echo can identify its request.
HEADER = struct.Struct("!QQ")  # Sequence number and client send time, both unsigned.
# Fill the remaining payload with zeros so all requests have the same size.
PADDING = bytes(PAYLOAD_BYTES - HEADER.size)
# Start the CSV schema with the class, timeline, sequence and client clock readings.
FIELDS = ("class_id", "mono_ts", "seq", "send_mono_ns", "recv_mono_ns",
          # Follow the identifiers with payload size, round-trip time and the missing-echo flag.
          "payload_bytes", "rtt_ms", "lost")


# Use fixed slots to keep the per-request objects compact during longer runs.
@dataclass(slots=True)
# Store the client-side evidence for one UDP request.
class Sample:
    # Identify requests by sequence even if the replies arrive out of order.
    seq: int
    # Keep the monotonic timestamp taken just before sending the request.
    sent_ns: int
    # Leave the receive time unset until a matching echo arrives within its deadline.
    received_ns: int | None = None

    # Expose the derived RTT as a sample attribute for logging and analysis.
    @property
    # Calculate one request's round-trip time in milliseconds.
    def rtt_ms(self):
        # Check whether the client recorded a valid echo for this request.
        if self.received_ns is None:
            # Leave the RTT unknown when no timely echo was recorded.
            return None
        # Subtract timestamps taken on the same client clock, then convert to milliseconds.
        return (self.received_ns - self.sent_ns) / NS_PER_MS

    # Convert the sample to the field names used in both packet log formats.
    def record(self):
        # Build a single packet record for the CSV or JSON Lines writer.
        return {
            # Label the traffic class and express the send time in seconds on the monotonic timeline.
            "class_id": "interactive", "mono_ts": self.sent_ns / NS_PER_S,
            # Pair the request identifier with its full-resolution send time.
            "seq": self.seq, "send_mono_ns": self.sent_ns,
            # Include the optional echo timestamp and the size of one application payload.
            "recv_mono_ns": self.received_ns, "payload_bytes": PAYLOAD_BYTES,
            # Store the measured RTT and mark the request as lost if a timely echo is missing.
            "rtt_ms": self.rtt_ms, "lost": int(self.received_ns is None),
        # Finish the record for this request.
        }


# Run the echo endpoint in the receiving host's namespace.
def serve(sock):
    # Announce the bound address immediately so the runner can observe server startup.
    print("Listening on %s:%d" % sock.getsockname(), flush=True)
    # Keep serving requests until the experiment stops the server.
    while True:
        # Read one byte beyond the expected size so oversized requests can be detected.
        packet, client = sock.recvfrom(PAYLOAD_BYTES + 1)
        # Echo only datagrams with the expected workload payload size.
        if len(packet) == PAYLOAD_BYTES:
            # Return the same bytes to the sending client's address and UDP port.
            sock.sendto(packet, client)


# Process a single incoming datagram on the client.
def read_echo(sock, peer, samples, timeout_ns):
    """Match one reply to its original request using the client clock."""
    # Read the candidate echo and its source address, allowing one extra byte for size checks.
    packet, sender = sock.recvfrom(PAYLOAD_BYTES + 1)
    # Timestamp receipt before decoding so parsing time is excluded from RTT.
    received_ns = time.monotonic_ns()
    # Require both the configured echo endpoint and the expected packet size.
    if sender != peer or len(packet) != PAYLOAD_BYTES:
        # Discard the unrelated or malformed datagram without changing a sample.
        return
    # Recover the request number and the original client timestamp from the echo.
    seq, sent_ns = HEADER.unpack_from(packet)
    # Check that the request exists and that the echoed padding matches the sent payload.
    if not 1 <= seq <= len(samples) or packet[HEADER.size:] != PADDING:
        # Ignore packets that cannot be matched to an intact workload request.
        return
    # Convert the one-based sequence number to its zero-based position in the send log.
    sample = samples[seq - 1]
    # Require the original timestamp to match and ignore duplicate replies.
    if (sample.sent_ns == sent_ns and sample.received_ns is None
            # Accept only replies received within this request's timeout.
            and received_ns - sent_ns <= timeout_ns):
        # Mark the sample as received using the client's recorded arrival time.
        sample.received_ns = received_ns


# Summarize either one send-time window or the full run.
def statistics(samples, duration_s):
    """Use nearest-rank RTT percentiles over the successful echoes."""
    # Sort only valid RTTs so missing echoes do not contribute artificial latency values.
    rtts = sorted(s.rtt_ms for s in samples if s.received_ns is not None)
    # Count all requests sent and those that received a timely echo.
    sent, received = len(samples), len(rtts)
    # Return the counts and metrics used in both interval and whole-run summaries.
    return {
        # Report missing echoes as the difference between requests and matched replies.
        "sent": sent, "received": received, "lost": sent - received,
        # Express round-trip echo loss as a percentage when at least one request was sent.
        "loss_pct": 100 * (sent - received) / sent if sent else None,
        # Select the nearest-rank median among the successful round trips.
        "p50_rtt_ms": rtts[math.ceil(0.50 * received) - 1] if rtts else None,
        # Select the nearest-rank 95th percentile to describe the slower successful round trips.
        "p95_rtt_ms": rtts[math.ceil(0.95 * received) - 1] if rtts else None,
        # Divide echoed application bits by the window duration to obtain Mbps.
        "echo_goodput_mbps": received * PAYLOAD_BYTES * 8 / duration_s / 1_000_000,
    # Finish the metrics for the supplied measurement period.
    }


# Write packet records assigned to this half-open send-time window.
def write_window(samples, first, start, end, origin, writer, stream):
    # Start scanning at the first sample not yet written to a previous window.
    last = first
    # Include successive requests sent before this window's end time.
    while last < len(samples) and samples[last].sent_ns < end:
        # Advance the exclusive end index past each eligible request.
        last += 1
    # Slice out the sends that belong to this window, regardless of when their echoes arrived.
    window = samples[first:last]
    # Visit each selected request in send order.
    for sample in window:
        # Convert its final echo status into the shared output schema.
        record = sample.record()
        # Choose the CSV output path when a dictionary writer was supplied.
        if writer:
            # Write the packet using the configured CSV columns.
            writer.writerow(record)
        # Use the JSON Lines path for the other supported log format.
        else:
            # Append one complete JSON object and newline for this request.
            stream.write(json.dumps(record) + "\n")
    # Make the completed window's packet records visible to log readers.
    stream.flush()
    # Use the window's actual duration, including a shorter final window, when calculating rates.
    summary = statistics(window, (end - start) / NS_PER_S)
    # Start the interval report with its start time relative to the workload's own clock origin.
    print(json.dumps({"event": "interval", "from_s": (start - origin) / NS_PER_S,
                      # Add the relative end time and calculated metrics, then publish the report immediately.
                      "to_s": (end - origin) / NS_PER_S, **summary}), flush=True)
    # Return the first index that the next window still needs to process.
    return last


# Run the client's paced request, echo collection and reporting loop.
def measure(sock, peer, duration_ns, timeout_ns, stream, csv_format):
    # Prepare a CSV writer only when the caller selected the CSV packet format.
    writer = csv.DictWriter(stream, FIELDS) if csv_format else None
    # Check whether the new packet log needs column names.
    if writer:
        # Write the header before emitting any packet records.
        writer.writeheader()

    # Accumulate the requests actually sent so replies can be matched by sequence number.
    samples = []
    # Track the first sample that has yet to be written to the packet log.
    first = 0
    # Establish the workload time origin on the local monotonic clock.
    start = time.monotonic_ns()
    # Compute the instant at which the client must stop issuing requests.
    stop = start + duration_ns
    # Make the first request due at the start of the first reporting window.
    next_send = window_start = start
    # Bound the first window by one second or the send deadline, whichever comes first.
    window_end = min(start + NS_PER_S, stop)
    # Keep handling sends and echoes until the final window has been written.
    while True:
        # Read the current time once for the window and send scheduling checks.
        now = time.monotonic_ns()
        # Finalize each send-time window only after its last echo could return.
        # Check whether the reporting window and its echo collection allowance have ended.
        if now >= window_end + timeout_ns:
            # Write the completed window and remember the first sample left for the next one.
            first = write_window(samples, first, window_start, window_end, start, writer, stream)
            # Check whether this window reached the end of the sending period.
            if window_end == stop:
                # Leave the collection loop after the last window has been reported.
                break
            # Start the next send-time window exactly where the previous one ended.
            window_start = window_end
            # Limit the next window to one second and clip it to the experiment stop time.
            window_end = min(stop, window_start + NS_PER_S)
            # Recheck the clock before scheduling more work in the new window.
            continue

        # Send when the next slot is due and the experiment still accepts new requests.
        if next_send <= now < stop:
            # Assign the next consecutive identifier based on requests actually sent.
            seq = len(samples) + 1
            # Take a fresh timestamp as close as possible to the socket send.
            sent_ns = time.monotonic_ns()
            # Recheck the deadline in case the scheduled process resumed after the run ended.
            if sent_ns < stop:
                # Send the identifying header and fixed padding in one UDP datagram.
                sock.sendto(HEADER.pack(seq, sent_ns) + PADDING, peer)
                # Record the request only after the socket send succeeds.
                samples.append(Sample(seq, sent_ns))
            # Skip elapsed slots after a scheduling stall. Never replay a backlog.
            # Advance to the first scheduled slot after the current send timestamp.
            next_send += ((sent_ns - next_send) // INTERVAL_NS + 1) * INTERVAL_NS

        # Set the latest wake-up time to the deadline for reporting this window.
        wake_at = window_end + timeout_ns
        # Check whether another request is still planned within the run.
        if next_send < stop and now < stop:
            # Wake earlier if the next packet must be sent before the reporting deadline.
            wake_at = min(wake_at, next_send)
        # Convert the remaining wait to seconds, using zero if the deadline has already passed.
        wait_s = max(0, wake_at - time.monotonic_ns()) / NS_PER_S
        # Wait until the socket is readable or the scheduling deadline arrives.
        if select.select([sock], [], [], wait_s)[0]:
            # Match one available echo before returning to the timing checks.
            read_echo(sock, peer, samples, timeout_ns)

    # Calculate whole-run metrics using the length of the sending period.
    summary = statistics(samples, duration_ns / NS_PER_S)
    # Label the final report and include the workload's monotonic start time.
    print(json.dumps({"event": "total", "start_mono_ns": start,
                      # Record the requested sending duration in seconds for later rate comparisons.
                      "duration_s": duration_ns / NS_PER_S,
                      # Include the echo deadline and all whole-run measurements, then flush the report.
                      "timeout_ms": timeout_ns / NS_PER_MS, **summary}), flush=True)
    # Indicate success to the runner if at least one timely echo was measured.
    return 0 if summary["received"] else 1


# Parse the workload invocation and start the chosen endpoint.
def main():
    # Use the module's workload description in the command-line help.
    parser = argparse.ArgumentParser(description=__doc__)
    # Require the caller to choose which endpoint role to run.
    modes = parser.add_subparsers(dest="role", required=True)
    # Register the h4 echo server role.
    server = modes.add_parser("server", help="Echo UDP requests in h4.")
    # Register the h1 timed request generator role.
    client = modes.add_parser("client", help="Send timed requests from h1.")
    # Default the server to the experiment's h4 IPv4 address.
    server.add_argument("--bind", default="10.0.0.4", help="Local server IPv4 address.")
    # Default the client to the experiment's h1 IPv4 address.
    client.add_argument("--bind", default="10.0.0.1", help="Local client IPv4 address.")
    # Give both roles the same service-port option so they can agree on an endpoint.
    for mode in (server, client):
        # Default to the interactive workload's UDP port and accept integer overrides.
        mode.add_argument("--port", type=int, default=5001, help="UDP service port (default 5001).")
    # Tell the client which host should receive its echo requests.
    client.add_argument("--peer", default="10.0.0.4", help="Echo server IPv4 address.")
    # Set the length of the sending period independently of the echo timeout.
    client.add_argument("--duration", type=float, default=5, help="Sending duration in seconds.")
    # Set the maximum time a request can wait for a valid echo.
    client.add_argument("--timeout-ms", type=float, default=250, help="Per-request echo deadline.")
    # Require an explicit path for the new per-request evidence file.
    client.add_argument("--log", type=Path, required=True, help="New packet log (.csv or .jsonl).")
    # Interpret the options for the selected endpoint role.
    args = parser.parse_args()
    # Reject port numbers outside the supported UDP service range.
    if not 1 <= args.port <= 65535:
        # Explain the accepted range in the CLI error.
        parser.error("--port must be between 1 and 65535")
    # Apply measurement and output validations only to the sending client.
    if args.role == "client":
        # Require a finite sending period that can be represented by the nanosecond timer.
        if not math.isfinite(args.duration) or args.duration < 1 / NS_PER_S:
            # Report the invalid duration before opening any sockets or files.
            parser.error("--duration must be at least one nanosecond and finite")
        # Check that the timeout in milliseconds converts to at least one nanosecond.
        if not math.isfinite(args.timeout_ms) or args.timeout_ms < 1 / NS_PER_MS:
            # Tell the caller why the requested echo deadline is invalid.
            parser.error("--timeout-ms must be at least one nanosecond and finite")
        # Check that the filename selects one of the two available packet formats.
        if args.log.suffix not in {".csv", ".jsonl"}:
            # Report the expected filename extensions to the caller.
            parser.error("--log must end in .csv or .jsonl")

    # Open an IPv4 datagram socket whose lifetime covers the selected role.
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        # Select the listening endpoint when the caller requested the server role.
        if args.role == "server":
            # Bind the server to its configured host address and known service port.
            sock.bind((args.bind, args.port))
            # Start echoing valid requests through the bound socket.
            serve(sock)
        # Set up the sender when the caller selected the client role.
        else:
            # Bind the client to its local address and let the kernel choose its source port.
            sock.bind((args.bind, 0))
            # Resolve the destination IPv4 address and pair it with the configured service port.
            peer = (socket.gethostbyname(args.peer), args.port)
            # Create any missing parent directories for the packet log.
            args.log.parent.mkdir(parents=True, exist_ok=True)
            # Create the output exclusively to avoid overwriting evidence from an earlier run.
            with args.log.open("x", encoding="utf-8", newline="") as stream:
                # Start the measurement with the destination and sending duration in nanoseconds.
                return measure(sock, peer, round(args.duration * NS_PER_S),
                               # Pass the echo deadline in nanoseconds and the newly opened packet log.
                               round(args.timeout_ms * NS_PER_MS), stream,
                               # Select CSV when requested by the suffix, leaving JSON Lines as the other format.
                               args.log.suffix == ".csv")


# Enter the CLI only when the file is executed as the workload program.
if __name__ == "__main__":
    # Handle interruptions and operational failures at the command-line boundary.
    try:
        # Return the selected endpoint's status to the experiment runner.
        sys.exit(main())
    # Catch a terminal interrupt during a live workload.
    except KeyboardInterrupt:
        # Return the conventional status for a command stopped with Ctrl+C.
        sys.exit(130)
    # Catch socket and filesystem errors raised while running the workload.
    except OSError as error:
        # Exit with a message identifying the UDP workload and the underlying error.
        sys.exit(f"UDP workload error: {error}")
