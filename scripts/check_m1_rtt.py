#!/usr/bin/env python3
"""Check the UDP clock in two Mininet host namespaces with known link delays."""

import argparse
import json
import os
import re
import select
import subprocess
import sys
from datetime import datetime
from pathlib import Path


ROOT = Path(__file__).resolve().parents[1]
WORKLOAD = ROOT / "workloads" / "interactive_udp.py"
DELAYS_MS = (2, 12)
TOLERANCE_MS = 5


def run_on(host, command, evidence=None):
    output, error, status = host.pexec(command)
    if evidence is not None:
        evidence.write_text(output, encoding="utf-8")
    if status:
        raise RuntimeError(f"{host.name}: {' '.join(command)} exited {status}\n{error or output}")
    return output


def measure_link(h1, h4, port, delay, output):
    profile = output / f"{delay}ms"
    profile.mkdir()
    units_ms = {"s": 1000, "ms": 1, "us": 0.001, "ns": 0.000001}
    with (profile / "qdisc.txt").open("x", encoding="utf-8") as log:
        for host in (h1, h4):
            interface = host.defaultIntf().name
            run_on(host, ["tc", "qdisc", "replace", "dev", interface, "root",
                          "netem", "delay", f"{delay}ms"])
            state = run_on(host, ["tc", "qdisc", "show", "dev", interface])
            log.write(f"{host.name} {interface}\n{state}\n")
            match = re.search(r"\bnetem\b[^\n]*?\bdelay\s+([\d.]+)(ns|us|ms|s)\b", state)
            if not match or float(match[1]) * units_ms[match[2]] != delay:
                raise RuntimeError(f"Unexpected delay on {interface}. See {profile / 'qdisc.txt'}")

    # Ping also resolves ARP before the timed UDP run.
    run_on(h1, ["ping", "-n", "-c", "5", "-i", "0.2", "-w", "5", h4.IP()],
           profile / "ping.txt")
    client = [sys.executable, str(WORKLOAD), "client", "--bind", h1.IP(),
              "--peer", h4.IP(), "--port", str(port), "--duration", "2",
              "--log", str(profile / "interactive.csv")]
    result, error, status = h1.pexec(client)
    (profile / "stats.jsonl").write_text(result, encoding="utf-8")
    if not result.strip() or status not in (0, 1):
        raise RuntimeError(f"{h1.name} client failed: {error or result}")
    total = json.loads(result.splitlines()[-1])
    if total.get("event") != "total":
        raise RuntimeError(f"Missing client total. See {profile / 'stats.jsonl'}")
    median = total["p50_rtt_ms"]
    expected = 2 * delay
    median_text = "unavailable" if median is None else f"{median:.3f} ms"
    print(f"{delay} ms per direction: expected {expected} ms, "
          f"UDP median {median_text}, {total['received']}/{total['sent']} echoes", flush=True)
    return {"one_way_ms": delay, "expected_rtt_ms": expected, "p50_rtt_ms": median,
            "received": total["received"], "sent": total["sent"],
            "passed": median is not None and total["received"] >= 50
                      and abs(median - expected) <= TOLERANCE_MS}


def check(output):
    from mininet.net import Mininet

    policies = json.loads((ROOT / "config/policies.json").read_text(encoding="utf-8"))
    scenarios = json.loads((ROOT / "config/scenarios.json").read_text(encoding="utf-8"))
    flow = {item["class_id"]: item for item in policies["classes"]}["interactive"]
    endpoints = {item["name"]: item for item in scenarios["hosts"]}
    source, destination = endpoints[flow["src_host"]], endpoints[flow["dst_host"]]
    port = flow["dst_port"]
    if (flow["ip_proto"] != 17 or source["ip"].split("/")[0] != flow["src_ip"]
            or destination["ip"].split("/")[0] != flow["dst_ip"]):
        raise ValueError("The interactive UDP policy and the topology must agree on the two hosts.")
    # Use a direct host pair to calibrate the UDP clock independently of routing or OpenFlow convergence.
    net = Mininet(controller=None, build=False)
    server = None
    try:
        h1 = net.addHost(source["name"], ip=source["ip"], mac=source["mac"])
        h4 = net.addHost(destination["name"], ip=destination["ip"], mac=destination["mac"])
        net.addLink(h1, h4)
        net.start()
        server = h4.popen([sys.executable, str(WORKLOAD), "server", "--bind", h4.IP(),
                           "--port", str(port)],
                          stdout=subprocess.PIPE, stderr=subprocess.STDOUT, text=True)
        if not select.select([server.stdout], [], [], 5)[0]:
            raise RuntimeError("The h4 server did not report readiness within five seconds.")
        message = server.stdout.readline().strip()
        if message != f"Listening on {h4.IP()}:{port}":
            raise RuntimeError(f"The h4 server failed to start: {message}")
        profiles = [measure_link(h1, h4, port, delay, output) for delay in DELAYS_MS]
    finally:
        if server is not None:
            server.terminate()
            try:
                server.wait(timeout=2)
            except subprocess.TimeoutExpired:
                server.kill()
                server.wait()
            server.stdout.close()
        net.stop()

    baseline, changed = profiles
    before, after = baseline["p50_rtt_ms"], changed["p50_rtt_ms"]
    delta = after - before if before is not None and after is not None else None
    expected_delta = changed["expected_rtt_ms"] - baseline["expected_rtt_ms"]
    passed = (all(p["passed"] for p in profiles) and delta is not None
              and abs(delta - expected_delta) <= TOLERANCE_MS)
    result = {"topology": "isolated h1-h4 direct link", "profiles": profiles,
              "median_delta_ms": delta, "expected_delta_ms": expected_delta,
              "tolerance_ms": TOLERANCE_MS, "passed": passed}
    (output / "check.json").write_text(json.dumps(result, indent=2) + "\n", encoding="utf-8")
    delta_text = "unavailable" if delta is None else f"{delta:.3f} ms"
    print(f"{'PASS' if passed else 'CHECK'}: median RTT change {delta_text} "
          f"(expected {expected_delta} ms). Evidence: {output}")
    return 0 if passed else 1


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--out", type=Path, help="New evidence directory.")
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("Mininet requires root. Run this check with sudo.")
    stamp = datetime.now().strftime("%Y%m%d-%H%M%S-%f")
    output = (args.out or ROOT / "results" / "raw" / f"m1-rtt-{stamp}").resolve()
    output.mkdir(parents=True, exist_ok=False)
    print(f"Saving measurement evidence in {output}", flush=True)
    return check(output)


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (ImportError, KeyError, OSError, RuntimeError, ValueError) as error:
        sys.exit(f"M1 calibration error: {error}")
