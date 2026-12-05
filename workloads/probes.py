#!/usr/bin/env python3
"""Measure four pinned UDP paths and relay their rolling metrics from the VM namespace."""

import argparse
import csv
import json
import math
import select
import socket
import struct
import sys
import time
import urllib.request
import uuid
from collections import deque
from contextlib import ExitStack
from dataclasses import dataclass
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
SECOND = 1_000_000_000
LOSS_HOLDBACK = 250_000_000
RECEIPT_WAIT = 2 * SECOND
LOSS_WINDOW = 5 * SECOND
# Include the receiver drain allowance and the next one-second report.
CALIBRATION_TIME = LOSS_WINDOW + RECEIPT_WAIT + SECOND
HEADER = struct.Struct("!16sQQ")
PADDING = bytes(64 - HEADER.size)
FIELDS = ("class_id", "mono_ts", "seq", "send_mono_ns", "recv_mono_ns", "payload_bytes",
          "rtt_ms", "lost", "branch_id", "forward_lost", "forward_recv_mono_ns")


@dataclass
class Probe:
    sent: int
    echo: int | None = None
    received: int | None = None


def write_json(path, data):
    temp = path.with_suffix(".tmp")
    temp.write_text(json.dumps(data, allow_nan=False), encoding="utf-8")
    temp.replace(path)


def line(stream, value):
    stream.write(json.dumps(value, separators=(",", ":"), allow_nan=False) + "\n")


def new_lines(stream):
    """Tail complete JSON lines; a partially written last record can be retried."""
    while True:
        pos = stream.tell()
        row = stream.readline()
        if not row.endswith("\n"):
            stream.seek(pos)
            return
        yield json.loads(row)


def server(args, branches):
    folder = args.run_dir
    run = uuid.uuid4()
    with ExitStack() as stack:
        sockets = {}
        for branch, spec in branches.items():
            sock = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
            sock.bind((args.bind, spec["udp_port"]))
            sockets[sock] = branch
        folder.mkdir(parents=True, exist_ok=False)
        ledger = stack.enter_context((folder / "h4-arrivals.jsonl").open("x", encoding="utf-8"))
        write_json(folder / "ready.json", {"run": run.hex})
        print("READY", flush=True)
        now = time.monotonic_ns()
        stop = now + round(args.max_seconds * SECOND)
        next_heartbeat = now
        done = folder / "sent-done.json"
        draining = False
        while (now := time.monotonic_ns()) < stop:
            if now >= next_heartbeat:
                # A watermark certifies that h4 has drained the datagrams already
                # queued for its application. A descheduled reader can have a backlog.
                queued = select.select(list(sockets), [], [], 0)[0]
                if not queued:
                    line(ledger, ["heartbeat", now])
                ledger.flush()
                next_heartbeat = now + (2_000_000 if queued else 50_000_000)
                if not draining and done.exists():
                    end = json.loads(done.read_text())["end_ns"] + RECEIPT_WAIT
                    draining = end <= stop
                    stop = min(stop, end)
            timeout = max(0, min(stop, next_heartbeat) - now) / SECOND
            readable, _, _ = select.select(list(sockets), [], [], timeout)
            for sock in readable:
                data, peer = sock.recvfrom(65)
                arrived = time.monotonic_ns()
                if len(data) != 64 or peer[0] != args.peer:
                    continue
                token, seq, sent = HEADER.unpack_from(data)
                if token != run.bytes or not seq or data[HEADER.size:] != PADDING:
                    continue
                line(ledger, [sockets[sock], seq, sent, arrived])
                sock.sendto(data, peer)
        checked = time.monotonic_ns()
        if select.select(list(sockets), [], [], 0)[0]:
            draining = False
        else:
            line(ledger, ["heartbeat", checked])
        ledger.flush()
        write_json(folder / "h4-done.json", {"complete": draining})
        if not draining:
            raise RuntimeError("Probe capture ended before the sender and receive queue finished.")


def ingest(stream, records, watermark):
    for event in new_lines(stream):
        if event[0] == "heartbeat":
            watermark = event[1]
            continue
        branch, seq, sent, arrival = event
        history = records[branch]
        if 0 < seq <= len(history):
            sample = history[seq - 1]
            if sample.sent == sent and sample.received is None and sent <= arrival:
                sample.received = arrival
    return watermark


def window(branch, spec, history, now, watermark, echoes):
    """Report h1 RTTs by echo time and forward delivery by mature send time."""
    while echoes and echoes[0].echo <= now - 2 * SECOND:
        echoes.popleft()
    rtts = sorted((s.echo - s.sent) / 1e6 for s in echoes)
    sent = missing = 0
    # A later sequence confirms progress on this path. Leave its unknown tail
    # pending for up to two seconds so that a paused receiver does not report
    # queued packets as lost. With fresh heartbeats a silent path still reaches 100% loss.
    progress = next((s.sent for s in reversed(history) if s.received is not None), 0)
    observed = min(now, watermark)
    upper = min(observed - LOSS_HOLDBACK, max(progress, observed - RECEIPT_WAIT))
    lower = upper - LOSS_WINDOW
    for sample in reversed(history):
        if sample.sent <= lower:
            break
        if sample.sent <= upper:
            sent += 1
            missing += sample.received is None
    # A missing receiver heartbeat makes forward loss unknown. A fresh heartbeat with missing receipts can establish loss.
    known = watermark > 0 and 0 <= now - watermark <= SECOND // 2 and sent > 0
    return {"branch_id": branch, "nodes": spec["nodes"], "mono_ts": now / SECOND,
            "samples": len(rtts), "p95_rtt_ms": rtts[math.ceil(0.95 * len(rtts)) - 1] if rtts else None,
            "loss_pct": 100 * missing / sent if known else None, "forward_samples": sent,
            "forward_window_end_s": upper / SECOND if known else None,
            "forward_window_complete": known and history[0].sent <= lower}


def save_packets(folder, records, complete):
    for branch, history in records.items():
        with (folder / f"probes_{branch}.csv").open("x", newline="", encoding="utf-8") as out:
            writer = csv.writer(out)
            writer.writerow(FIELDS)
            for seq, sample in enumerate(history, start=1):
                rtt = (sample.echo - sample.sent) / 1e6 if sample.echo is not None else None
                forward_loss = 0 if sample.received is not None else (1 if complete else None)
                writer.writerow(("probe", sample.sent / SECOND, seq, sample.sent, sample.echo, 64,
                                 rtt, int(sample.echo is None), branch, forward_loss, sample.received))


def open_probe_sockets(stack, branches, bind, peer):
    sockets = {}
    for branch, spec in branches.items():
        sock = stack.enter_context(socket.socket(socket.AF_INET, socket.SOCK_DGRAM))
        sock.bind((bind, 0))
        sockets[sock] = (branch, (peer, spec["udp_port"]))
    return sockets


def client(args, branches):
    folder = args.run_dir
    run = bytes.fromhex(json.loads((folder / "ready.json").read_text())["run"])
    records = {branch: [] for branch in branches}
    echoes = {branch: deque() for branch in branches}
    period = round(SECOND / args.pps)
    with ExitStack() as stack:
        reports = stack.enter_context((folder / "windows.jsonl").open("x", encoding="utf-8"))
        arrivals = stack.enter_context((folder / "h4-arrivals.jsonl").open(encoding="utf-8"))
        timed = open_probe_sockets(stack, branches, args.bind, args.peer)
        calibration = open_probe_sockets(stack, branches, args.bind, args.peer) if args.calibrate else {}
        active = calibration or timed
        # Only one group sends at a time. Keep both groups open for late echoes.
        sockets = {**calibration, **timed}
        start = next_send = time.monotonic_ns()
        write_json(folder / "client-start.json", {"start_mono_ns": start})
        handoff = start + (CALIBRATION_TIME if calibration else 0)
        end = handoff + round(args.duration * SECOND)
        next_report = start + SECOND
        watermark = 0
        notified = False
        while True:
            now = time.monotonic_ns()
            if not notified and now >= next_report and (folder / "stop.request").exists():
                end = min(end, now)
            if now >= end and not notified:
                write_json(folder / "sent-done.json", {"end_ns": end})
                notified = True
            if now >= next_report and next_report <= end:
                watermark = ingest(arrivals, records, watermark)
                now = time.monotonic_ns()
                for branch, spec in branches.items():
                    line(reports, window(branch, spec, records[branch], now, watermark, echoes[branch]))
                reports.flush()
                next_report += ((now - next_report) // SECOND + 1) * SECOND
            if now >= end + RECEIPT_WAIT:
                break
            if next_send <= now < end:
                switching = active is calibration and now >= handoff
                if switching:
                    active = timed
                    first_seq = {b: len(records[b]) + 1 for b in branches}
                    end = now + round(args.duration * SECOND)
                for sock, (branch, peer) in active.items():
                    sent = time.monotonic_ns()
                    if sent >= end:
                        break
                    history = records[branch]
                    sock.sendto(HEADER.pack(run, len(history) + 1, sent) + PADDING, peer)
                    history.append(Probe(sent))
                if switching:
                    first = min(records[b][seq - 1].sent for b, seq in first_seq.items())
                    write_json(folder / "timed-start.json", {
                        "start_mono_ns": first, "first_seq": first_seq,
                        "calibration_start_mono_ns": min(records[b][0].sent for b in branches),
                        "calibration_source_ports": {b: s.getsockname()[1] for s, (b, _) in calibration.items()},
                        "timed_source_ports": {b: s.getsockname()[1] for s, (b, _) in timed.items()},
                    })
                    end = first + round(args.duration * SECOND)
                next_send += ((time.monotonic_ns() - next_send) // period + 1) * period
            wake_at = end + RECEIPT_WAIT
            if next_send < end and now < end:
                wake_at = min(wake_at, next_send)
            if next_report <= end:
                wake_at = min(wake_at, next_report)
            if not notified:
                wake_at = min(wake_at, end)
            timeout = max(0, wake_at - time.monotonic_ns()) / SECOND
            readable, _, _ = select.select(list(sockets), [], [], timeout)
            for sock in readable:
                data, source = sock.recvfrom(65)
                arrived = time.monotonic_ns()
                branch, peer = sockets[sock]
                if source != peer or len(data) != 64 or data[HEADER.size:] != PADDING:
                    continue
                token, seq, sent = HEADER.unpack_from(data)
                if token == run and 0 < seq <= len(records[branch]):
                    sample = records[branch][seq - 1]
                    if sample.sent == sent and sample.echo is None and arrived >= sent:
                        sample.echo = arrived
                        echoes[branch].append(sample)
        end_path = folder / "h4-done.json"
        wait_until = time.monotonic() + 2
        while not end_path.exists() and time.monotonic() < wait_until:
            time.sleep(0.02)
        complete = end_path.exists() and json.loads(end_path.read_text())["complete"]
        ingest(arrivals, records, watermark)
    save_packets(folder, records, complete)
    write_json(folder / "finished.json", {"start_mono_ns": start, "end_mono_ns": end,
                                         "h4_complete": complete, "pps_per_branch": args.pps})
    if not complete:
        raise RuntimeError("Missing complete h4 evidence. Unobserved forward deliveries are unknown.")


def relay(args, base_url):
    """POST from the VM's network namespace, where 127.0.0.1 reaches the controller."""
    folder = args.run_dir
    until = time.monotonic() + args.max_seconds
    source = folder / "windows.jsonl"
    while not source.exists() and time.monotonic() < until:
        time.sleep(0.05)
    url = (args.url or base_url).rstrip("/") + "/probe-metrics"
    timed_start = None
    marker = folder / "timed-start.json"
    with source.open(encoding="utf-8") as rows, (folder / "posts.jsonl").open("x", encoding="utf-8") as log:
        while time.monotonic() < until:
            finished = (folder / "finished.json").exists()
            for row in new_lines(rows):
                posted = {"branch_id": row["branch_id"], "mono_ts": row["mono_ts"]}
                # The sender writes this marker atomically when it sends the first timed probe.
                if args.after_calibration and timed_start is None and marker.is_file():
                    timed_start = json.loads(marker.read_text(encoding="utf-8"))["start_mono_ns"] / SECOND
                if args.after_calibration and (timed_start is None or row["mono_ts"] < timed_start):
                    posted["reason"] = "Calibration observation before the first timed probe."
                elif args.full_windows and not row.get("forward_window_complete"):
                    posted["reason"] = "The receiver has not observed a complete five-second loss window."
                elif row["loss_pct"] is None or time.monotonic() - row["mono_ts"] > 2:
                    posted["reason"] = "Missing forward evidence or stale window."
                else:
                    keys = ("branch_id", "nodes", "p95_rtt_ms", "loss_pct", "samples", "mono_ts")
                    payload = json.dumps({k: row[k] for k in keys}, allow_nan=False).encode()
                    req = urllib.request.Request(url, data=payload, headers={"Content-Type": "application/json"})
                    try:
                        with urllib.request.urlopen(req, timeout=1.0) as response:
                            posted["status"] = response.status
                            receipt = json.load(response)
                            posted["accepted"] = (isinstance(receipt, dict) and receipt.get("accepted") is True
                                                  and receipt.get("branch_id") == row["branch_id"]
                                                  and receipt.get("nodes") == row["nodes"]
                                                  and receipt.get("mono_ts") == row["mono_ts"])
                            if not posted["accepted"]:
                                posted["reason"] = "The response did not acknowledge this branch and sample."
                    except (OSError, ValueError) as error:
                        posted["reason"] = str(error)
                line(log, posted)
            log.flush()
            if finished:
                return
            time.sleep(0.05)
    raise RuntimeError("The probe relay reached its timeout.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    roles = parser.add_subparsers(dest="role", required=True)
    rx, tx, publisher = [roles.add_parser(name) for name in ("server", "client", "relay")]
    for role in (rx, tx, publisher):
        role.add_argument("--run-dir", required=True, type=Path)
        role.add_argument("--config", type=Path, default=ROOT / "config/policies.json")
    for role, local, peer in ((rx, "10.0.0.4", "10.0.0.1"), (tx, "10.0.0.1", "10.0.0.4")):
        role.add_argument("--bind", default=local)
        role.add_argument("--peer", default=peer)
    for role in (rx, publisher):
        role.add_argument("--max-seconds", type=int, default=180)
    tx.add_argument("--duration", type=float, default=90)
    tx.add_argument("--calibrate", action="store_true",
                    help="Send eight seconds of calibration probes before starting the timed probe streams.")
    tx.add_argument("--pps", type=int, choices=range(50, 101), metavar="50..100", default=100)
    publisher.add_argument("--url", help="Controller base URL in the root network namespace.")
    publisher.add_argument("--full-windows", action="store_true",
                           help="Publish only observations with a complete five-second forward-loss interval.")
    publisher.add_argument("--after-calibration", action="store_true",
                           help="Start policy reports at the sender's timed-start marker. All windows remain logged.")
    args = parser.parse_args()
    if hasattr(args, "duration") and (not math.isfinite(args.duration) or args.duration < 1):
        parser.error("--duration must be finite and at least one second")
    cfg = json.loads(args.config.read_text())
    if args.role == "relay":
        return relay(args, cfg["controller_rest_url"])
    (server if args.role == "server" else client)(args, cfg["probe_branches"])


if __name__ == "__main__":
    try:
        main()
    except (OSError, RuntimeError, ValueError, KeyError) as error:
        sys.exit(f"Probe workload error: {error}")
