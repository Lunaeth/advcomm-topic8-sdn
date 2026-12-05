#!/usr/bin/env python3
"""Send paced sensor readings and reconcile h3's actual sends with h6's receipts.

Run server and client in Mininet namespaces that share a VM and a run directory.
The UDP stream is one-way. The shared files coordinate capture and carry no readings.
"""

import argparse
import csv
import json
import math
import os
import select
import socket
import struct
import sys
import time
import uuid
from contextlib import contextmanager
from pathlib import Path


NS_PER_S = 1_000_000_000
PERIOD_NS = 5_000_000
GRACE_NS = 100_000_000
PAYLOAD_BYTES = 125
HEADER = struct.Struct("!16sQQ")  # Run UUID, sequence number and sender monotonic time.
PADDING = bytes(PAYLOAD_BYTES - HEADER.size)
FIELDS = ("class_id", "mono_ts", "seq", "send_mono_ns", "recv_mono_ns",
          "payload_bytes", "rtt_ms", "lost", "reordered", "late_after_gap")


@contextmanager
def output_file(path):
    """Publish a complete file so other namespaces never read a partial ledger."""
    temporary = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    try:
        with temporary.open("x", encoding="utf-8", newline="") as stream:
            yield stream
        temporary.replace(path)
    finally:
        temporary.unlink(missing_ok=True)


def publish(path, value):
    with output_file(path) as stream:
        json.dump(value, stream, separators=(",", ":"), allow_nan=False)
        stream.write("\n")


def read_json(path):
    return json.loads(path.read_text(encoding="utf-8"))


def receive(args):
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind((args.bind, args.port))
        # A fresh directory prevents a previous run's completion signal or data being reused.
        args.run_dir.mkdir(parents=True, exist_ok=False)
        token = uuid.uuid4()
        start = time.monotonic_ns()
        publish(args.run_dir / "ready.json", {"run": token.hex, "start_ns": start})
        print(f"Listening on {args.bind}:{args.port}", flush=True)
        cutoff = start + round(args.max_seconds * NS_PER_S)
        next_check = start
        sender_complete = False
        receipts = []
        sent_path = args.run_dir / "sent.json"
        while time.monotonic_ns() < cutoff:
            now = time.monotonic_ns()
            if not sender_complete and now >= next_check:
                next_check = now + 20_000_000
                if sent_path.exists():
                    sender = read_json(sent_path)
                    if sender["run"] != token.hex:
                        raise ValueError("Sender and receiver run IDs differ.")
                    deadline = sender["end_ns"] + GRACE_NS
                    sender_complete = deadline <= cutoff
                    cutoff = min(cutoff, deadline)
            wait = min(0.02, max(0, cutoff - time.monotonic_ns()) / NS_PER_S)
            if select.select([sock], [], [], wait)[0]:
                data, peer = sock.recvfrom(PAYLOAD_BYTES + 1)
                rx_ns = time.monotonic_ns()
                if len(data) != PAYLOAD_BYTES or peer[0] != args.peer:
                    continue
                run, seq, sent_ns = HEADER.unpack_from(data)
                if run == token.bytes and seq > 0 and data[HEADER.size:] == PADDING:
                    receipts.append((seq, sent_ns, rx_ns))
        publish(args.run_dir / "receipts.json", {
            "run": token.hex, "complete": sender_complete, "arrivals": receipts,
        })
        if not sender_complete:
            raise RuntimeError("Capture ended before the sender and its reorder grace finished.")


def send(args):
    ready = read_json(args.run_dir / "ready.json")
    token = uuid.UUID(hex=ready["run"])
    # Exclusive creation also prevents two senders from using the same sequence space.
    with (args.run_dir / "client.started").open("x", encoding="ascii") as stream:
        stream.write(f"{os.getpid()}\n")
    with socket.socket(socket.AF_INET, socket.SOCK_DGRAM) as sock:
        sock.bind((args.bind, 0))
        peer = (args.peer, args.port)
        times = []
        start = next_send = time.monotonic_ns()
        end = start + round(args.duration * NS_PER_S)
        while next_send < end:
            remaining = next_send - time.monotonic_ns()
            if remaining > 0:
                time.sleep(remaining / NS_PER_S)
            now = time.monotonic_ns()
            if now >= end:
                break
            packet = HEADER.pack(token.bytes, len(times) + 1, now) + PADDING
            sock.sendto(packet, peer)
            times.append(now)
            # Skip missed slots rather than sending a burst after a scheduling delay.
            next_send += ((now - next_send) // PERIOD_NS + 1) * PERIOD_NS
    publish(args.run_dir / "sent.json", {
        "run": token.hex, "start_ns": start, "end_ns": end, "send_ns": times,
    })
    print(f"Sent {len(times)} sensor datagrams.", flush=True)


def reconcile(sender, receiver):
    """Accept unique receipts through the final 100 ms drain, including out-of-order data."""
    times = sender["send_ns"]
    complete = receiver is not None and receiver["complete"]
    if receiver is not None and receiver["run"] != sender["run"]:
        raise ValueError("Sender and receiver logs belong to different runs.")

    received = {}
    gap_since = {}
    duplicates = reordered = late_after_gap = 0
    highest = 0
    arrivals = receiver["arrivals"] if receiver is not None else ()
    for seq, sent_ns, rx_ns in arrivals:
        # Match both sequence and send timestamp to the sender ledger before counting a delivery.
        if not 1 <= seq <= len(times) or times[seq - 1] != sent_ns:
            continue
        if rx_ns < sent_ns or rx_ns > sender["end_ns"] + GRACE_NS:
            continue
        # Each reading contributes payload bytes only once, even when the receiver logs extra copies.
        if seq in received:
            duplicates += 1
            continue
        for skipped in range(highest + 1, seq):
            gap_since[skipped] = rx_ns
        out_of_order = int(seq < highest)
        first_gap_ns = gap_since.pop(seq, rx_ns)
        late = int(rx_ns - first_gap_ns > GRACE_NS)
        # A late unique arrival still proves forward delivery. Count lateness separately.
        received[seq] = (rx_ns, out_of_order, late)
        late_after_gap += late
        reordered += out_of_order
        highest = max(highest, seq)

    rows = []
    for seq, sent_ns in enumerate(times, start=1):
        rx_ns, out_of_order, late = received.get(seq, (None, None, None))
        lost = 0 if rx_ns is not None else (1 if complete else None)
        rows.append(dict(zip(FIELDS, (
            "sensor", sent_ns / NS_PER_S, seq, sent_ns, rx_ns,
            PAYLOAD_BYTES, None, lost, out_of_order, late,
        ))))

    duration_s = (sender["end_ns"] - sender["start_ns"]) / NS_PER_S
    missing = len(times) - len(received) if complete else None
    summary = {
        "class_id": "sensor", "start_mono_ns": sender["start_ns"], "duration_s": duration_s,
        "sent": len(times), "received": len(received) if complete else None,
        "lost": missing, "loss_pct": 100 * missing / len(times) if complete and times else None,
        "duplicates": duplicates if complete else None, "reordered": reordered if complete else None,
        "goodput_mbps": len(received) * PAYLOAD_BYTES * 8 / duration_s / 1e6 if complete else None,
        "late_after_gap": late_after_gap if complete else None,
        "reorder_grace_ms": GRACE_NS // 1_000_000, "receiver_complete": bool(complete),
    }
    return rows, summary


def summarize(args):
    sent = read_json(args.run_dir / "sent.json")
    path = args.run_dir / "receipts.json"
    rows, result = reconcile(sent, read_json(path) if path.exists() else None)
    log = args.run_dir / f"sensor.{args.format}"
    # An incomplete capture may be summarized provisionally and then summarized again.
    with output_file(log) as stream:
        if args.format == "csv":
            writer = csv.DictWriter(stream, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(rows)
        else:
            for row in rows:
                stream.write(json.dumps(row, separators=(",", ":")) + "\n")
    publish(args.run_dir / "summary.json", result)
    print(json.dumps(result, indent=2))
    return 0 if result["receiver_complete"] else 2


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    roles = parser.add_subparsers(dest="role", required=True)
    server = roles.add_parser("server", help="Start h6 first, with a new run directory.")
    client = roles.add_parser("client", help="Send h3 readings to the active receiver.")
    report = roles.add_parser("summarize", help="Join both ledgers and write packet and summary files.")
    for role in (server, client, report):
        role.add_argument("--run-dir", type=Path, required=True)
    for role, local, peer in ((server, "10.0.0.6", "10.0.0.3"), (client, "10.0.0.3", "10.0.0.6")):
        role.add_argument("--bind", default=local)
        role.add_argument("--peer", default=peer)
        role.add_argument("--port", type=int, default=5003)
    server.add_argument("--max-seconds", type=float, default=180, help="Maximum capture duration.")
    client.add_argument("--duration", type=float, default=70, help="Sending duration in seconds.")
    report.add_argument("--format", choices=("csv", "jsonl"), default="csv")
    args = parser.parse_args()
    if args.role == "summarize":
        return summarize(args)
    seconds = args.max_seconds if args.role == "server" else args.duration
    if not math.isfinite(seconds) or seconds < 1 / NS_PER_S or not 1 <= args.port <= 65535:
        parser.error("Specify a positive duration of at least 1 ns and a port from 1 to 65535.")
    if args.role == "server":
        receive(args)
    else:
        send(args)
    return 0


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, RuntimeError, ValueError) as error:
        sys.exit(f"Sensor workload error: {error}")
