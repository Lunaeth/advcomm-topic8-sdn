#!/usr/bin/env python3
"""Measure application RTT with a paced UDP echo workload between h1 and h4."""

import argparse
import csv
import json
import math
import select
import socket
import struct
import sys
import time
from dataclasses import dataclass
from pathlib import Path


NS_PER_S = 1_000_000_000
NS_PER_MS = 1_000_000
INTERVAL_NS = 2 * NS_PER_MS
PAYLOAD_BYTES = 250
HEADER = struct.Struct("!QQ")  # Sequence number and client send time, both unsigned.
PADDING = bytes(PAYLOAD_BYTES - HEADER.size)
FIELDS = ("class_id", "mono_ts", "seq", "send_mono_ns", "recv_mono_ns",
          "payload_bytes", "rtt_ms", "lost")


@dataclass(slots=True)
class Sample:
    seq: int
    sent_ns: int
    received_ns: int | None = None

    @property
    def rtt_ms(self):
        if self.received_ns is None:
            return None
        return (self.received_ns - self.sent_ns) / NS_PER_MS

    def record(self):
        return {
            "class_id": "interactive", "mono_ts": self.sent_ns / NS_PER_S,
            "seq": self.seq, "send_mono_ns": self.sent_ns,
            "recv_mono_ns": self.received_ns, "payload_bytes": PAYLOAD_BYTES,
            "rtt_ms": self.rtt_ms, "lost": int(self.received_ns is None),
        }


def serve(sock):
    print("Listening on %s:%d" % sock.getsockname(), flush=True)
    while True:
        packet, client = sock.recvfrom(PAYLOAD_BYTES + 1)
        if len(packet) == PAYLOAD_BYTES:
            sock.sendto(packet, client)


def read_echo(sock, peer, samples, timeout_ns):
    """Match one reply to its original request using the client clock."""
    packet, sender = sock.recvfrom(PAYLOAD_BYTES + 1)
    received_ns = time.monotonic_ns()
    if sender != peer or len(packet) != PAYLOAD_BYTES:
        return
    seq, sent_ns = HEADER.unpack_from(packet)
    if not 1 <= seq <= len(samples) or packet[HEADER.size:] != PADDING:
        return
    sample = samples[seq - 1]
    # Both timestamps come from the client. Matching the original send time also rejects stale echoes with a reused sequence.
    if (sample.sent_ns == sent_ns and sample.received_ns is None
            and received_ns - sent_ns <= timeout_ns):
        sample.received_ns = received_ns


def statistics(samples, duration_s):
    """Use nearest-rank RTT percentiles over the successful echoes."""
    # Silent requests remain in the loss denominator; only replies received before their deadline contribute an RTT.
    rtts = sorted(s.rtt_ms for s in samples if s.received_ns is not None)
    sent, received = len(samples), len(rtts)
    return {
        "sent": sent, "received": received, "lost": sent - received,
        "loss_pct": 100 * (sent - received) / sent if sent else None,
        "p50_rtt_ms": rtts[math.ceil(0.50 * received) - 1] if rtts else None,
        "p95_rtt_ms": rtts[math.ceil(0.95 * received) - 1] if rtts else None,
        "echo_goodput_mbps": received * PAYLOAD_BYTES * 8 / duration_s / 1_000_000,
    }


def write_window(samples, first, start, end, origin, writer, stream):
    last = first
    while last < len(samples) and samples[last].sent_ns < end:
        last += 1
    window = samples[first:last]
    for sample in window:
        record = sample.record()
        if writer:
            writer.writerow(record)
        else:
            stream.write(json.dumps(record) + "\n")
    stream.flush()
    summary = statistics(window, (end - start) / NS_PER_S)
    print(json.dumps({"event": "interval", "from_s": (start - origin) / NS_PER_S,
                      "to_s": (end - origin) / NS_PER_S, **summary}), flush=True)
    return last


def measure(sock, peer, duration_ns, timeout_ns, stream, csv_format):
    writer = csv.DictWriter(stream, FIELDS) if csv_format else None
    if writer:
        writer.writeheader()

    samples = []
    first = 0
    start = time.monotonic_ns()
    stop = start + duration_ns
    next_send = window_start = start
    window_end = min(start + NS_PER_S, stop)
    while True:
        now = time.monotonic_ns()
        # Finalize each send-time window only after its last echo could return.
        if now >= window_end + timeout_ns:
            first = write_window(samples, first, window_start, window_end, start, writer, stream)
            if window_end == stop:
                break
            window_start = window_end
            window_end = min(stop, window_start + NS_PER_S)
            continue

        if next_send <= now < stop:
            seq = len(samples) + 1
            sent_ns = time.monotonic_ns()
            if sent_ns < stop:
                sock.sendto(HEADER.pack(seq, sent_ns) + PADDING, peer)
                samples.append(Sample(seq, sent_ns))
            # Skip elapsed slots after a scheduling stall. Never replay a backlog.
            next_send += ((sent_ns - next_send) // INTERVAL_NS + 1) * INTERVAL_NS

        wake_at = window_end + timeout_ns
        if next_send < stop and now < stop:
            wake_at = min(wake_at, next_send)
        wait_s = max(0, wake_at - time.monotonic_ns()) / NS_PER_S
        if select.select([sock], [], [], wait_s)[0]:
            read_echo(sock, peer, samples, timeout_ns)

    summary = statistics(samples, duration_ns / NS_PER_S)
    print(json.dumps({"event": "total", "start_mono_ns": start,
                      "duration_s": duration_ns / NS_PER_S,
                      "timeout_ms": timeout_ns / NS_PER_MS, **summary}), flush=True)
    return 0 if summary["received"] else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_subparsers(dest="role", required=True)
    server = modes.add_parser("server", help="Echo UDP requests in h4.")
    client = modes.add_parser("client", help="Send timed requests from h1.")
    server.add_argument("--bind", default="10.0.0.4", help="Local server IPv4 address.")
    client.add_argument("--bind", default="10.0.0.1", help="Local client IPv4 address.")
    for mode in (server, client):
        mode.add_argument("--port", type=int, default=5001, help="UDP service port (default 5001).")
    client.add_argument("--peer", default="10.0.0.4", help="Echo server IPv4 address.")
    client.add_argument("--duration", type=float, default=5, help="Sending duration in seconds.")
    client.add_argument("--timeout-ms", type=float, default=250, help="Per-request echo deadline.")
    client.add_argument("--log", type=Path, required=True, help="New packet log (.csv or .jsonl).")
    args = parser.parse_args()
    if not 1 <= args.port <= 65535:
        parser.error("--port must be between 1 and 65535")
    if args.role == "client":
        if not math.isfinite(args.duration) or args.duration < 1 / NS_PER_S:
            parser.error("--duration must be at least one nanosecond and finite")
        if not math.isfinite(args.timeout_ms) or args.timeout_ms < 1 / NS_PER_MS:
            parser.error("--timeout-ms must be at least one nanosecond and finite")
        if args.log.suffix not in {".csv", ".jsonl"}:
            parser.error("--log must end in .csv or .jsonl")

    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        if args.role == "server":
            sock.bind((args.bind, args.port))
            serve(sock)
        else:
            sock.bind((args.bind, 0))
            peer = (socket.gethostbyname(args.peer), args.port)
            args.log.parent.mkdir(parents=True, exist_ok=True)
            with args.log.open("x", encoding="utf-8", newline="") as stream:
                return measure(sock, peer, round(args.duration * NS_PER_S),
                               round(args.timeout_ms * NS_PER_MS), stream,
                               args.log.suffix == ".csv")


if __name__ == "__main__":
    try:
        sys.exit(main())
    except KeyboardInterrupt:
        sys.exit(130)
    except OSError as error:
        sys.exit(f"UDP workload error: {error}")
