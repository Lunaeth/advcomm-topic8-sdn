#!/usr/bin/env python3
"""Check the sensor workload on an isolated h3-h6 link or on IPv4 loopback."""

import argparse
import csv
import json
import math
import os
import select
import subprocess
import sys
from contextlib import ExitStack
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PROGRAM = ROOT / "workloads" / "sensor_udp.py"


def read_config(filename):
    return json.loads((ROOT / "config" / filename).read_text(encoding="utf-8"))


def finish(process):
    if process.poll() is None:
        process.terminate()
        try:
            process.wait(timeout=2)
        except subprocess.TimeoutExpired:
            process.kill()
            process.wait()
    process.stdout.close()


def exercise(start_server, start_client, local, remote, port, duration, folder, stack):
    command = [sys.executable, str(PROGRAM)]
    common = ["--port", str(port), "--run-dir", str(folder)]
    pipes = dict(stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
    server = start_server(command + ["server", *common, "--bind", remote, "--peer", local,
                                     "--max-seconds", str(duration + 10)], **pipes)
    stack.callback(finish, server)
    # Wait for the receiver to bind before sending. Packets sent during setup would otherwise resemble link loss.
    if not select.select([server.stdout], [], [], 5)[0]:
        raise RuntimeError("The sensor receiver did not start within five seconds.")
    first = server.stdout.readline().strip()
    if first != f"Listening on {remote}:{port}":
        raise RuntimeError(f"Receiver failed to start: {first}")
    client = start_client(command + ["client", *common, "--bind", local, "--peer", remote,
                                     "--duration", str(duration)], **pipes)
    stack.callback(finish, client)
    message = client.communicate(timeout=duration + 5)[0]
    if client.returncode:
        raise RuntimeError(f"Sender failed: {message}")
    message = server.communicate(timeout=6)[0]
    if server.returncode:
        raise RuntimeError(f"Receiver failed: {message}")
    subprocess.run(command + ["summarize", "--run-dir", str(folder)], check=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--loopback", action="store_true", help="Use IPv4 loopback for a local smoke test.")
    parser.add_argument("--out", type=Path, help="New directory for this run.")
    parser.add_argument("--duration", type=float, default=5, help="Send time in seconds (default 5).")
    args = parser.parse_args()
    if not math.isfinite(args.duration) or args.duration < 1:
        parser.error("--duration must be finite and at least one second")
    if not args.loopback and os.geteuid() != 0:
        parser.error("Mininet requires sudo. Use --loopback for an unprivileged run.")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    folder = (args.out or ROOT / "results" / "raw" / f"m2-sensor-{stamp}").resolve()
    policy = next(c for c in read_config("policies.json")["classes"] if c["class_id"] == "sensor")
    scenario = read_config("scenarios.json")
    addresses = {h["name"]: h for h in scenario["hosts"]}
    topology = "IPv4 loopback" if args.loopback else "isolated Mininet h3-h6 link"
    print(f"Measuring on {topology}. Evidence in {folder}", flush=True)
    with ExitStack() as stack:
        if args.loopback:
            start_server = start_client = subprocess.Popen
            local = remote = "127.0.0.1"
        else:
            from mininet.net import Mininet

            net = Mininet(controller=None, build=False)
            stack.callback(net.stop)
            src, dst = (addresses[policy[k]] for k in ("src_host", "dst_host"))
            h3 = net.addHost(src["name"], ip=src["ip"], mac=src["mac"])
            h6 = net.addHost(dst["name"], ip=dst["ip"], mac=dst["mac"])
            net.addLink(h3, h6)
            net.start()
            local, remote = h3.IP(), h6.IP()
            if (local, remote) != (policy["src_ip"], policy["dst_ip"]):
                raise ValueError("The policy endpoints do not match the topology.")
            stdout, stderr, rc = h3.pexec(["ping", "-n", "-c", "1", "-W", "2", remote])
            if rc:
                raise RuntimeError(f"Warm-up ping failed: {stdout} {stderr}")
            start_server, start_client = h6.popen, h3.popen
        exercise(start_server, start_client, local, remote, policy["dst_port"],
                 args.duration, folder, stack)

    stats = json.loads((folder / "summary.json").read_text())
    with (folder / "sensor.csv").open(newline="", encoding="utf-8") as stream:
        rows = list(csv.DictReader(stream))
    ok = (stats["receiver_complete"] and stats["sent"] > 0 and len(rows) == stats["sent"]
          and stats["received"] + stats["lost"] == stats["sent"]
          and stats["goodput_mbps"] >= policy["min_goodput_mbps"]
          and stats["loss_pct"] <= policy["max_loss_pct"])
    print(f"{'PASS' if ok else 'CHECK'}: {stats['received']}/{stats['sent']} unique packets; "
          f"forward loss {stats['loss_pct']:.3f}%, goodput {stats['goodput_mbps']:.3f} Mbps.")
    return 0 if ok else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ImportError, OSError, RuntimeError, ValueError, subprocess.SubprocessError) as error:
        sys.exit(f"Sensor check failed: {error}")
