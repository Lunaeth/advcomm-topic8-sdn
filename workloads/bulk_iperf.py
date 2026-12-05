#!/usr/bin/env python3
"""Run a paced TCP transfer from h2 to h5 and export receiver-side goodput."""

import argparse
import csv
import json
import math
import signal
import subprocess
import sys
import time
from pathlib import Path


FIELDS = ("class_id", "mono_ts", "seq", "send_mono_ns", "recv_mono_ns", "payload_bytes",
          "rtt_ms", "lost", "interval_s", "goodput_mbps", "relative_start_s", "relative_end_s")


def read(path):
    return json.loads(path.read_text(encoding="utf-8"))


def owned_listener(pid, port):
    """Detect this server's listening socket without opening a control connection."""
    root = Path("/proc") / str(pid)
    try:
        inodes = {p.readlink().name for p in (root / "fd").iterdir()}
        for row in (root / "net/tcp").read_text().splitlines()[1:]:
            fields = row.split()
            if (int(fields[1].split(":")[1], 16) == port and fields[3] == "0A"
                    and f"socket:[{fields[9]}]" in inodes):
                return True
    except FileNotFoundError:
        pass
    return False


def run_endpoint(args):
    folder = args.run_dir
    server = args.role == "server"
    if server:
        folder.mkdir(parents=True, exist_ok=False)
    raw = folder / f"{args.role}.json"
    options = ["iperf3", "-4", "-J", "-i", "1", "-p", str(args.port), "-B", args.bind]
    if server:
        options.extend(["-s", "-1"])
    else:
        options.extend(["-c", args.peer, "-t", str(args.duration), "-b", f"{args.rate_mbps}M"])
    error_file = folder / f"{args.role}.err"
    marker = folder / f"{args.role}-clock.json"
    command = [sys.executable, str(Path(__file__).with_name("iperf_clock.py")), args.role, str(marker), *options]
    with raw.open("x", encoding="utf-8") as stdout, error_file.open("x", encoding="utf-8") as stderr:
        started = time.monotonic_ns()
        child = subprocess.Popen(command, stdout=stdout, stderr=stderr)
        try:
            if server:
                deadline = time.monotonic() + 5
                while child.poll() is None and not owned_listener(child.pid, args.port):
                    if time.monotonic() >= deadline:
                        raise RuntimeError("iperf3 did not open its listening socket within five seconds.")
                    time.sleep(0.02)
                if child.poll() is None:
                    print(f"Listening on {args.bind}:{args.port}", flush=True)
            try:
                status = child.wait(timeout=args.max_seconds)
            except subprocess.TimeoutExpired as error:
                raise RuntimeError(f"iperf3 {args.role} exceeded its {args.max_seconds} s wall-clock "
                                   f"limit. See {raw} and {error_file}.") from error
            ended = time.monotonic_ns()
        finally:
            if child.poll() is None:
                child.terminate()
                try:
                    child.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    child.kill()
                    child.wait()
    try:
        document = read(raw)
    except json.JSONDecodeError as error:
        detail = error_file.read_text(encoding="utf-8").strip() or "No complete JSON report"
        raise RuntimeError(f"iperf3 {args.role}: {detail}. See {raw}.") from error
    if status or document.get("error"):
        raise RuntimeError(f"iperf3 {args.role}: {document.get('error', status)}. See {raw}.")
    with (folder / f"{args.role}-time.json").open("x", encoding="utf-8") as stream:
        json.dump({"start_ns": started, "end_ns": ended}, stream)


def start_bounds(folder, role, earliest, elapsed):
    """Bound this endpoint's interval origin on the shared VM monotonic clock."""
    end = read(folder / f"{role}-time.json")["end_ns"] / 1e9
    marker = folder / f"{role}-clock.json"
    if marker.is_file():
        data = read(marker)
        lower, upper = (data[key] / 1e9 for key in ("stream_created_ns", "test_started_ns"))
        if not earliest <= lower <= upper <= end:
            raise ValueError(f"Inconsistent native iperf3 {role} start timestamps.")
        return lower, upper, "iperf3 stream creation and test start"
    upper = end - elapsed
    if upper < earliest - 0.002:
        raise ValueError(f"Inconsistent process-time bounds for the iperf3 {role}.")
    return earliest, max(upper, earliest), "process launch and exit"


def measurements(folder):
    server, client = (read(folder / name) for name in ("server.json", "client.json"))
    start = server["start"]
    # The shared iperf cookie ties both reports to one transfer, even when several trials use the same addresses.
    if not start.get("cookie") or start["cookie"] != client["start"].get("cookie"):
        raise ValueError("iperf3 client and server session identifiers differ.")
    test = start["test_start"]
    if test["protocol"] != "TCP" or test["reverse"] or test.get("bidir"):
        raise ValueError("The bulk class requires a forward TCP transfer.")
    # Receiver intervals measure delivered payload. Sender pacing and retransmission counts answer different questions.
    intervals = [i["sum"] for i in server["intervals"] if not i["sum"].get("omitted")]
    if not intervals or any(i.get("sender") is not False for i in intervals):
        raise ValueError("A TCP receiver interval report is required from h5.")
    launch = read(folder / "client-time.json")["start_ns"] / 1e9
    first, last, receiver_clock = start_bounds(folder, "server", launch, intervals[-1]["end"])
    tx_first, tx_last, sender_clock = start_bounds(folder, "client", launch, client["end"]["sum_sent"]["seconds"])
    origin = (first + last) / 2
    rows = []
    for interval in intervals:
        duration, size = interval["seconds"], interval["bytes"]
        if not math.isfinite(duration) or duration <= 0 or size < 0:
            raise ValueError("A receiver interval has invalid duration or byte count.")
        # TCP intervals have no application packet ID, per-packet RTT, or loss flag.
        rows.append({
            "class_id": "bulk", "mono_ts": origin + interval["end"],
            "seq": None, "send_mono_ns": None, "recv_mono_ns": None,
            "payload_bytes": size, "rtt_ms": None, "lost": None, "interval_s": duration,
            "goodput_mbps": size * 8 / duration / 1e6,
            "relative_start_s": interval["start"], "relative_end_s": interval["end"],
        })
    rx = server["end"]["sum_received"]
    if not math.isfinite(rx["seconds"]) or rx["seconds"] <= 0 or rx["bytes"] < 0:
        raise ValueError("The receiver summary has invalid duration or byte count.")
    connection = start["connected"][0]
    summary = {
        "class_id": "bulk", "source": "iperf3 TCP receiver",
        "sender_ip": connection["remote_host"], "receiver_ip": connection["local_host"],
        "receiver_port": connection["local_port"], "target_mbps": test["target_bitrate"] / 1e6,
        "requested_duration_s": test["duration"],
        "receiver_bytes": rx["bytes"], "receiver_seconds": rx["seconds"],
        "goodput_mbps": rx["bytes"] * 8 / rx["seconds"] / 1e6,
        "sender_retransmits": client["end"]["sum_sent"].get("retransmits"),
        "start_mono_s_estimate": origin,
        "alignment_uncertainty_ms": (last - first) * 500,
        "receiver_clock_source": receiver_clock, "sender_clock_source": sender_clock,
        "sender_start_bounds_s": [tx_first, tx_last],
    }
    return rows, summary


def summarize(args):
    rows, summary = measurements(args.run_dir)
    with (args.run_dir / f"bulk.{args.format}").open("w", encoding="utf-8", newline="") as output:
        if args.format == "csv":
            writer = csv.DictWriter(output, fieldnames=FIELDS)
            writer.writeheader()
            writer.writerows(rows)
        else:
            for row in rows:
                output.write(json.dumps(row) + "\n")
    (args.run_dir / "summary.json").write_text(json.dumps(summary, indent=2) + "\n", encoding="utf-8")
    print(json.dumps(summary, indent=2))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    roles = parser.add_subparsers(dest="role", required=True)
    server, client, report = [roles.add_parser(r) for r in ("server", "client", "summarize")]
    for role in (server, client, report):
        role.add_argument("--run-dir", type=Path, required=True)
    for role, address in ((server, "10.0.0.5"), (client, "10.0.0.2")):
        role.add_argument("--bind", default=address)
        role.add_argument("--port", type=int, default=5002)
    server.add_argument("--max-seconds", type=int, default=180)
    client.add_argument("--max-seconds", type=int,
                        help="Wall-clock limit including setup and report exchange (default: duration + 15).")
    client.add_argument("--peer", default="10.0.0.5")
    client.add_argument("--duration", type=int, default=70)
    client.add_argument("--rate-mbps", type=float, default=25)
    report.add_argument("--format", choices=("csv", "jsonl"), default="csv")
    args = parser.parse_args()
    if args.role == "summarize":
        return summarize(args)
    if not 1 <= args.port <= 65535:
        parser.error("--port must be in 1..65535")
    if args.role == "client" and (args.duration < 1 or not math.isfinite(args.rate_mbps)
                                  or args.rate_mbps <= 0):
        parser.error("The sending duration and pacing rate must be positive.")
    if args.max_seconds is None:
        args.max_seconds = args.duration + 15
    if args.max_seconds < 1 or (args.role == "client" and args.max_seconds <= args.duration):
        parser.error("--max-seconds must be positive and exceed the client's sending duration")
    run_endpoint(args)


def stop(_signal, _frame):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, stop)
    try:
        main()
    except KeyboardInterrupt:
        sys.exit(130)
    except (OSError, ValueError, KeyError, IndexError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f"Bulk workload error: {error}")
