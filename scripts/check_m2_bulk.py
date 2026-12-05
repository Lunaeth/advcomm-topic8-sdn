#!/usr/bin/env python3
"""Measure one paced TCP transfer on a direct h2-h5 link or on IPv4 loopback."""

import argparse
import json
import math
import os
import select
import subprocess
import sys
from contextlib import ExitStack, contextmanager
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
PROGRAM = ROOT / "workloads" / "bulk_iperf.py"


def endpoints(flow, loopback, stack):
    """Return each endpoint's process launcher and its actual source address."""
    if loopback:
        return subprocess.Popen, "127.0.0.2", subprocess.Popen, "127.0.0.5"

    from mininet.net import Mininet

    config = json.loads((ROOT / "config/scenarios.json").read_text(encoding="utf-8"))
    hosts = {host["name"]: host for host in config["hosts"]}
    net = Mininet(controller=None, build=False)
    stack.callback(net.stop)
    src, dst = (hosts[flow[key]] for key in ("src_host", "dst_host"))
    sender = net.addHost(src["name"], ip=src["ip"], mac=src["mac"])
    receiver = net.addHost(dst["name"], ip=dst["ip"], mac=dst["mac"])
    net.addLink(sender, receiver)
    net.start()
    if (sender.IP(), receiver.IP()) != (flow["src_ip"], flow["dst_ip"]):
        raise ValueError("The bulk policy addresses disagree with the Mininet hosts.")
    out, err, status = sender.pexec(["ping", "-n", "-c", "1", "-W", "2", receiver.IP()])
    if status:
        raise RuntimeError(f"Warm-up ping failed: {out} {err}")
    return sender.popen, sender.IP(), receiver.popen, receiver.IP()


@contextmanager
def running(launch, arguments):
    command = [sys.executable, str(PROGRAM), *arguments]
    with launch(command, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True) as process:
        try:
            yield process
        finally:
            if process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=4)
                except subprocess.TimeoutExpired:
                    process.kill()


def finish(process, timeout, label):
    output, _ = process.communicate(timeout=timeout)
    if process.returncode:
        raise RuntimeError(f"{label} exited {process.returncode}: {output.strip()}")


def check(args):
    config = json.loads((ROOT / "config/policies.json").read_text(encoding="utf-8"))
    flow = {item["class_id"]: item for item in config["classes"]}["bulk"]
    if flow["ip_proto"] != 6:
        raise ValueError("The bulk policy must specify TCP.")
    # The policy supplies two different rates: pacing controls the sender, while the minimum goodput is checked at the receiver.
    port, rate, minimum = flow["dst_port"], flow["demand_mbps"], flow["min_goodput_mbps"]
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    folder = (args.out or ROOT / "results" / "raw" / f"m2-bulk-{stamp}").resolve()
    setup = "IPv4 loopback" if args.loopback else f"isolated Mininet {flow['src_host']}-{flow['dst_host']} link"
    print(f"Measuring on {setup}. Evidence in {folder}", flush=True)
    with ExitStack() as stack:
        send, local, receive, remote = endpoints(flow, args.loopback, stack)
        common = ["--run-dir", str(folder), "--port", str(port)]
        server = stack.enter_context(running(receive, ["server", *common, "--bind", remote,
                                                       "--max-seconds", str(args.duration + 20)]))
        if not select.select([server.stdout], [], [], 8)[0]:
            raise RuntimeError("The iperf3 receiver did not report readiness within eight seconds.")
        message = server.stdout.readline().strip()
        if message != f"Listening on {remote}:{port}":
            raise RuntimeError(f"The receiver could not start: {message or 'no output'}")
        client = stack.enter_context(running(send, ["client", *common, "--bind", local, "--peer", remote,
                                                    "--rate-mbps", str(rate), "--duration", str(args.duration)]))
        finish(client, args.duration + 18, "TCP sender")
        finish(server, 6, "TCP receiver")
    subprocess.run([sys.executable, str(PROGRAM), "summarize", "--run-dir", str(folder)], check=True)
    report = json.loads((folder / "summary.json").read_text(encoding="utf-8"))
    if ((report["sender_ip"], report["receiver_ip"], report["receiver_port"]) != (local, remote, port)
            or report["requested_duration_s"] != args.duration or not math.isclose(report["target_mbps"], rate)):
        raise ValueError("The recorded endpoints, port, duration or pacing rate differ from the test settings.")
    goodput = report["goodput_mbps"]
    passed = goodput >= minimum
    evidence = {"setup": setup, "min_goodput_mbps": minimum, "passed": passed, **report}
    (folder / "check.json").write_text(json.dumps(evidence, indent=2) + "\n", encoding="utf-8")
    count = report["sender_retransmits"]
    repeats = "unavailable" if count is None else str(count)
    print(f"{'PASS' if passed else 'CHECK'}: receiver goodput {goodput:.3f} Mbps "
          f"(target >= {minimum:g} Mbps). Sender TCP retransmissions: {repeats}.")
    return 0 if passed else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--duration", type=int, default=10, help="Transfer time in seconds (default 10).")
    parser.add_argument("--out", type=Path, help="New directory for raw reports, intervals and the result.")
    parser.add_argument("--loopback", action="store_true", help="Use Linux loopback without Mininet.")
    args = parser.parse_args()
    if args.duration < 1:
        parser.error("--duration must be a positive integer")
    if not args.loopback and os.geteuid() != 0:
        parser.error("Run the Mininet check with sudo or use --loopback.")
    return check(args)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ImportError, OSError, KeyError, ValueError, RuntimeError, subprocess.SubprocessError) as error:
        sys.exit(f"Bulk check failed: {error}")
