#!/usr/bin/env python3
"""Verify controller forwarding in six-switch Mininet using short service exchanges."""

import argparse
import json
import math
import os
from pathlib import Path
import re
import runpy
import select
import socket
import socketserver
import subprocess
import sys
import time


def serve(proto, port):
    class Echo(socketserver.BaseRequestHandler):
        def handle(self):
            if proto == "udp":
                message, sock = self.request
                sock.sendto(message, self.client_address)
            else:
                self.request.sendall(self.request.makefile("rb").readline(128))

    server_class = socketserver.UDPServer if proto == "udp" else socketserver.TCPServer
    with server_class(("", port), Echo) as server:
        print("READY", flush=True)
        server.serve_forever()


def client(proto, ip, port):
    print("READY", flush=True)
    if not sys.stdin.readline():
        return
    started = time.monotonic()
    successes = 0
    for sequence in range(8):
        data = f"{port} check {sequence}\n".encode()
        kind = socket.SOCK_DGRAM if proto == "udp" else socket.SOCK_STREAM
        with socket.socket(socket.AF_INET, kind) as sock:
            sock.settimeout(1.25)
            try:
                sock.connect((ip, port))
                sock.sendall(data)
                reply = sock.recv(128) if proto == "udp" else sock.makefile("rb").readline(128)
                successes += reply == data
            except OSError:
                pass
        time.sleep(0.12)
    print(json.dumps({"start": started, "end": time.monotonic(), "sent": 8, "echoed": successes}))


def ready(process):
    if not select.select([process.stdout], [], [], 15)[0] or process.stdout.readline().strip() != "READY":
        raise RuntimeError(f"Service process {process.pid} did not become ready")


def run_services(net, tests):
    processes, clients = [], {}
    script = str(Path(__file__).resolve())
    try:
        for name, (src, dst, proto, port, _, _) in tests.items():
            server = net[dst].popen([sys.executable, script, "_serve", proto, str(port)],
                                    stdout=subprocess.PIPE, text=True)
            processes.append(server)
            ready(server)
            child = net[src].popen([sys.executable, script, "_client", proto, net[dst].IP(), str(port)],
                                   stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True)
            clients[name] = child
            processes.append(child)
        for child in clients.values():
            ready(child)
        for child in clients.values():
            child.stdin.write("GO\n")
            child.stdin.flush()
        results = {}
        for name, child in clients.items():
            output, _ = child.communicate(timeout=30)
            if child.returncode:
                raise RuntimeError(f"{name} client exited {child.returncode}")
            result = json.loads(output)
            results[name] = result
            print(f"{name} returned {result['echoed']}/{result['sent']} application echoes.")
            if not result["echoed"]:
                raise RuntimeError(f"{name} received no echoes")
        overlap = min(row["end"] for row in results.values()) - max(row["start"] for row in results.values())
        if overlap <= 0:
            raise RuntimeError("Service intervals did not overlap")
        print(f"Common traffic interval: {overlap:.3f} s")
        return results
    finally:
        for process in processes:
            if process.poll() is None:
                process.terminate()
        for process in processes:
            try:
                process.wait(timeout=2)
            except subprocess.TimeoutExpired:
                process.kill()
                process.wait()


def planned_tests(policies, mode):
    tests = {}
    for name, branch in policies["probe_branches"].items():
        tests[f"probe-{name}"] = ("h1", "h4", "udp", branch["udp_port"], branch["cookie"], name)
    if mode == "B1":
        fixed = {"interactive": "P1", "bulk": "P2", "sensor": "P3"}
        for rule in policies["classes"]:
            name = rule["class_id"]
            proto = {6: "tcp", 17: "udp"}[rule["ip_proto"]]
            tests[name] = (rule["src_host"], rule["dst_host"], proto, rule["dst_port"],
                           rule["cookie"], fixed[name])
    return tests


def read_tables(switches):
    return {sw: subprocess.check_output(["ovs-ofctl", "-O", "OpenFlow13", "--no-names",
                                         "dump-flows", sw], text=True) for sw in sorted(switches)}


def route_counts(tables, tests, cfg, mode):
    hosts = {h["name"]: h for h in cfg["hosts"]}
    counts = {}
    # In this fixture B2 starts unassigned. An application cookie already present would mask a stale rule from an earlier run.
    if mode == "B2" and any(re.search(r"cookie=0x3[123],", table) for table in tables.values()):
        raise ValueError("Found application rules while waiting for the first B2 assignment")
    for name, (src, dst, proto, port, cookie, branch) in tests.items():
        first, last = hosts[src], hosts[dst]
        links = [link for link in cfg["core_links"] if link["branch"] == branch]
        edge = next(link for link in links if link["u"] == first["switch"])
        tail = next(link for link in links if link["v"] == last["switch"])
        ports = {first["switch"]: (first["switch_port"], edge["u_port"]),
                 edge["v"]: (edge["v_port"], tail["u_port"]),
                 last["switch"]: (tail["v_port"], last["switch_port"])}
        src_ip, dst_ip = first["ip"].split("/")[0], last["ip"].split("/")[0]
        for sw, table in tables.items():
            lines = [line for line in table.splitlines() if f"cookie={cookie}," in line]
            if sw not in ports:
                if lines:
                    raise ValueError(f"{name}: unexpected {cookie} entries at {sw}")
                continue
            if len(lines) != 2:
                raise ValueError(f"{name}: expected two {cookie} entries at {sw}, found {len(lines)}")
            in_port, out_port = ports[sw]
            # The same service port is the destination on requests and the source on replies; the expected switch ports also reverse.
            directions = [("forward", src_ip, dst_ip, "dst", in_port, out_port),
                          ("reverse", dst_ip, src_ip, "src", out_port, in_port)]
            for direction, ip1, ip2, suffix, ingress, egress in directions:
                for line in lines:
                    match, action = line.split(" actions=", 1)
                    terms = set(item.strip() for item in match.split(","))
                    priority = 200 if name.startswith("probe-") else 300
                    required = {proto, f"in_port={ingress}", f"priority={priority}", "table=0"}
                    required.update([f"nw_src={ip1}", f"nw_dst={ip2}"])
                    service = {f"tp_{suffix}={port}", f"{proto}_{suffix}={port}"}
                    if required <= terms and terms & service and action == f"output:{egress}":
                        counts[name, sw, direction] = int(re.search(r"\bn_packets=(\d+)", match)[1])
                        break
                else:
                    raise ValueError(f"{name}: {sw} has no expected {direction} rule")
    return counts


def snapshot(path, since=0):
    """Wait for all physical ports to supply a fresh controller sample."""
    deadline = time.monotonic() + 15
    while time.monotonic() < deadline:
        try:
            document = json.loads(path.read_text())
            topology = document.get("topology", document)
            rows = topology["port_counters"]
            ports = {(row["dpid"], row["port"]): row for row in rows}
            core = [(d, p) for d in (2, 3, 4, 5) for p in (1, 2)]
            if (len(topology["links"]) == 8 and len(topology["hosts"]) == 6 and
                    set(topology["switches"]) == set(range(1, 7)) and
                    all(k in ports and ports[k]["interval_s"] is not None and
                        ports[k]["mono_ts"] > since for k in core)):
                return document, ports
        except (FileNotFoundError, ValueError, KeyError):
            pass
        time.sleep(0.2)
    raise RuntimeError("Controller snapshot did not supply fresh counters for eight transit ports")


def save(folder, filename, content):
    if folder:
        (folder / filename).write_text(content)


def save_ovs_ports(folder, when):
    if folder:
        dumps = [subprocess.check_output(["ovs-ofctl", "-O", "OpenFlow13", "--no-names",
                                          "dump-ports", sw], text=True) for sw in ("s2", "s3", "s4", "s5")]
        save(folder, f"ovs-ports-{when}.txt", "\n".join(f"[s{i}]\n{s}" for i, s in enumerate(dumps, 2)))


def check_topology(document, cfg):
    dpids = {s["name"]: int(s["dpid"], 16) for s in cfg["switches"]}
    expected_links = {frozenset(((dpids[l["u"]], l["u_port"]), (dpids[l["v"]], l["v_port"])))
                      for l in cfg["core_links"]}
    reported_links = {frozenset(((l["u"], l["u_port"]), (l["v"], l["v_port"])))
                      for l in document["links"]}
    expected_hosts = {(h["ip"].split("/")[0], h["mac"], dpids[h["switch"]], h["switch_port"])
                      for h in cfg["hosts"]}
    reported_hosts = {(h["ip"], h["mac"], h["dpid"], h["port"]) for h in document["hosts"]}
    if reported_links != expected_links or reported_hosts != expected_hosts:
        raise RuntimeError("Controller topology disagrees with configured host or core ports")


def verify(net, cfg, policies, args):
    from check_m1_controller import connected_switches
    tests = planned_tests(policies, args.mode)
    switches = {sw.name for sw in net.switches}
    c = cfg["controller"]
    target = f"tcp:{c['ip']}:{c['openflow_port']}"
    deadline = time.monotonic() + 55
    while True:
        try:
            if len(switches) != 6 or not switches <= connected_switches(target):
                raise ValueError("Waiting for six connected switches")
            tables = read_tables(switches)
            before = route_counts(tables, tests, cfg, args.mode)
            break
        except ValueError:
            if time.monotonic() >= deadline:
                raise
            time.sleep(0.3)
    print(f"{args.mode}: six OpenFlow switches connected; {len(before)} directional rules matched.")
    save(args.evidence, "flows-before.txt", "\n".join(f"[{s}]\n{t}" for s, t in tables.items()))
    if net.pingAll(timeout=2) != 0:
        raise RuntimeError("pingall lost one or more of 30 packets")
    print("pingall: 30/30")
    for host in net.hosts:
        stdout, stderr, status = host.pexec("ip", "-j", "-4", "neigh", "show")
        if status:
            raise RuntimeError(stderr)
        neighbors = {row["dst"]: row.get("lladdr") for row in json.loads(stdout)}
        if any(neighbors.get(peer.IP()) != peer.MAC() for peer in net.hosts if peer != host):
            raise RuntimeError(f"{host.name}: incomplete peer IP/MAC mappings {neighbors}")
    print("ARP: each of six hosts resolved all five peers to the configured MAC.")
    if args.snapshot:
        document, ports_before = snapshot(args.snapshot)
        if document.get("mode") != args.mode:
            raise RuntimeError(f"Controller reports {document.get('mode')}; expected {args.mode}")
        check_topology(document, cfg)
        save(args.evidence, "controller-before.json", json.dumps(document, indent=2))
    save_ovs_ports(args.evidence, "before")
    service_results = run_services(net, tests)
    deadline = time.monotonic() + 7
    while True:
        tables = read_tables(switches)
        after = route_counts(tables, tests, cfg, args.mode)
        if all(after[key] > before[key] for key in before):
            break
        if time.monotonic() >= deadline:
            missing = [key for key in before if after[key] <= before[key]]
            raise RuntimeError(f"Expected traffic on all tested flows. No increase on {missing}")
        time.sleep(0.25)
    save(args.evidence, "flows-after.txt", "\n".join(f"[{s}]\n{t}" for s, t in tables.items()))
    report = []
    for name, sw, direction in sorted(before):
        key = name, sw, direction
        report.append(dict(service=name, switch=sw, direction=direction, before=before[key], after=after[key]))
    for name, spec in tests.items():
        delta = [row["after"] - row["before"] for row in report if row["service"] == name]
        print(f"{name}: {spec[4]} on {spec[5]}; six directional rule deltas {delta}")
    if args.snapshot:
        document, ports_after = snapshot(args.snapshot, max(row["end"] for row in service_results.values()))
        save(args.evidence, "controller-after.json", json.dumps(document, indent=2))
        for dpid in (2, 3, 4, 5):
            for port in (1, 2):
                key = dpid, port
                before_row, after_row = ports_before[key], ports_after[key]
                rx = after_row["rx_packets"] - before_row["rx_packets"]
                tx = after_row["tx_packets"] - before_row["tx_packets"]
                if min(rx, tx) <= 0:
                    raise RuntimeError(f"Transit port {key} did not report bidirectional traffic")
                for direction in ("rx", "tx"):
                    mbps = 8 * after_row[f"delta_{direction}_bytes"] / after_row["interval_s"] / 1e6
                    pps = after_row[f"delta_{direction}_packets"] / after_row["interval_s"]
                    if not (math.isclose(after_row[f"{direction}_mbps"], mbps) and
                            math.isclose(after_row[f"{direction}_pps"], pps)):
                        raise RuntimeError(f"Unexpected {direction} rate calculation at {key}")
                print(f"s{dpid}:{port} controller port stats RX +{rx}, TX +{tx}, "
                      f"last sample interval {after_row['interval_s']:.3f} s")
    save_ovs_ports(args.evidence, "after")
    save(args.evidence, "services.json", json.dumps(service_results, indent=2))
    save(args.evidence, "flow-deltas.json", json.dumps(report, indent=2))


def main():
    from mininet.link import TCLink
    from mininet.net import Mininet
    from mininet.node import OVSSwitch, RemoteController

    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--topology", type=Path, default=root / "topology/topology.py")
    parser.add_argument("--mode", choices=["B1", "B2"], required=True,
                        help="Match the running controller; B2 expects no policy assignment yet.")
    parser.add_argument("--snapshot", type=Path, help="Controller's ACN_TOPOLOGY_SNAPSHOT path")
    parser.add_argument("--evidence", type=Path, help="Directory for flow tables and JSON evidence")
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("Use sudo with a Python interpreter that can import Mininet.")
    if args.evidence:
        args.evidence.mkdir(parents=True, exist_ok=True)
    topology = runpy.run_path(str(args.topology.resolve()))
    cfg = topology["load_config"]()
    policies = json.loads((root / "config/policies.json").read_text())
    topo = topology["Group5Topo"](cfg=cfg)
    active = subprocess.check_output(["ovs-vsctl", "list-br"], text=True).splitlines()
    if set(active).intersection(topo.switches()):
        raise RuntimeError("A project topology is already running")
    c = cfg["controller"]
    net = Mininet(topo=topo, switch=OVSSwitch, link=TCLink, controller=None, build=False)
    try:
        net.addController(c["name"], controller=RemoteController, ip=c["ip"], port=c["openflow_port"])
        net.build()
        net.start()
        verify(net, cfg, policies, args)
    finally:
        net.stop()
    print("PASS")


if __name__ == "__main__":
    if sys.argv[1:2] == ["_serve"]:
        serve(sys.argv[2], int(sys.argv[3]))
    elif sys.argv[1:2] == ["_client"]:
        client(sys.argv[2], sys.argv[3], int(sys.argv[4]))
    else:
        try:
            main()
        except (ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            sys.exit(f"FAIL: {exc}")
