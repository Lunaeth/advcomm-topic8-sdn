#!/usr/bin/env python3
"""Verify the running M1 controller on Asma's six-switch Mininet topology."""

import argparse
import json
import os
import platform
import re
import runpy
import subprocess
import sys
import time
from importlib.metadata import PackageNotFoundError, version
from pathlib import Path


def command(*args):
    return subprocess.check_output(args, text=True, timeout=10).strip()


def ovs_table(table, columns):
    data = json.loads(command("ovs-vsctl", "--format=json", "--columns=" + columns,
                              "list", table))
    return [dict(zip(data["headings"], row)) for row in data["data"]]


def connected_switches(target):
    controllers = {row["_uuid"][1] for row in ovs_table("Controller", "_uuid,target,is_connected")
                   if row["target"] == target and row["is_connected"]}
    connected = set()
    for row in ovs_table("Bridge", "name,controller"):
        kind, value = row["controller"]
        refs = [value] if kind == "uuid" else [ref[1] for ref in value]
        if controllers.intersection(refs):
            connected.add(row["name"])
    return connected


def flow_snapshot(switches, hops, source_ip, dest_ip):
    counters, misses, misplaced = {}, set(), set()
    for switch in switches:
        dump = command("ovs-ofctl", "-O", "OpenFlow13", "--no-names", "dump-flows", switch)
        for line in dump.splitlines():
            if " actions=" not in line:
                continue
            match, action = line.split(" actions=", 1)
            fields = {field.strip() for field in match.split(",")}
            if "table=0" not in fields:
                continue
            if re.search(r"\bpriority=0$", match) and action.startswith("CONTROLLER:"):
                misses.add(switch)
            if "icmp" not in fields or not action.startswith("output:"):
                continue
            if switch not in hops:
                misplaced.add(switch)
                continue
            ingress, egress = hops[switch]
            directions = [("forward", source_ip, dest_ip, ingress, egress),
                          ("reverse", dest_ip, source_ip, egress, ingress)]
            for direction, src, dst, port_in, port_out in directions:
                required = {"cookie=0x11", "priority=150", f"in_port={port_in}",
                            f"nw_src={src}", f"nw_dst={dst}"}
                if required <= fields and action == f"output:{port_out}":
                    counters[switch, direction] = int(re.search(r"\bn_packets=(\d+)", match)[1])
    return counters, misses, misplaced


def verify(net, config):
    by_name = {host["name"]: host for host in config["hosts"]}
    src, dst = by_name["h1"], by_name["h4"]
    h1, h4 = net["h1"], net["h4"]
    path = [src["switch"], "s2", dst["switch"]]
    ports = {}
    for link in config["core_links"]:
        if link["branch"] == "P1":
            ports[link["u"], link["v"]] = link["u_port"]
            ports[link["v"], link["u"]] = link["v_port"]
    # Build expected ingress and egress ports from the topology so a successful ping on the wrong branch cannot pass.
    hops = {path[0]: (src["switch_port"], ports[path[0], path[1]]),
            path[1]: (ports[path[1], path[0]], ports[path[1], path[2]]),
            path[2]: (ports[path[2], path[1]], dst["switch_port"])}
    switches = {s.name for s in net.switches}
    if switches != {"s1", "s2", "s3", "s4", "s5", "s6"}:
        raise RuntimeError(f"Expected the six project switches, found {sorted(switches)}")
    remote = config["controller"]
    target = f"tcp:{remote['ip']}:{remote['openflow_port']}"
    deadline = time.monotonic() + 45
    while True:
        connected = switches & connected_switches(target)
        before, misses, misplaced = flow_snapshot(sorted(switches), hops, h1.IP(), h4.IP())
        # Expect one rule per direction at each of the three P1 switches before generating test traffic.
        if connected == switches and misses == switches and len(before) == 6:
            break
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Timed out waiting for {target}. Connected={sorted(connected)}, "
                               f"table_miss={sorted(misses)}, P1_rules={sorted(before)}")
        time.sleep(0.5)
    print(f"Connected to {target} via OpenFlow13: {', '.join(sorted(connected))}")
    print(f"Controller table misses on {', '.join(sorted(misses))}. P1 directions ready: {len(before)}")
    if misplaced:
        raise RuntimeError(f"Unexpected ICMP forwarding on {sorted(misplaced)}")

    # Mininet's pexec returns the process status as well as both output streams.
    output, error, status = h1.pexec("env", "LC_ALL=C", "ping", "-n", "-c", "3", "-W", "2", h4.IP())
    print(output.strip(), flush=True)
    if status or not re.search(r"3 packets transmitted, 3 received\b", output):
        raise RuntimeError(f"h1 to h4 did not return all 3 echoes (exit {status}). {error.strip()}")
    device = h1.defaultIntf().name
    raw, error, status = h1.pexec("ip", "-j", "-4", "neigh", "show", "to", h4.IP())
    if status:
        raise RuntimeError(f"Cannot read h1's neighbor table (exit {status}). {error.strip()}")
    neighbors = json.loads(raw)
    print(f"h1 ARP entry: {json.dumps(neighbors)}")
    if not any(entry.get("dst") == h4.IP() and entry.get("dev") == device
               and entry.get("lladdr", "").lower() == dst["mac"].lower() for entry in neighbors):
        raise RuntimeError(f"Expected {h4.IP()} at {dst['mac']} on {device}")

    # OVS may publish datapath counters after the last echo has already returned.
    deadline = time.monotonic() + 5
    while True:
        after, misses, misplaced = flow_snapshot(sorted(switches), hops, h1.IP(), h4.IP())
        if (before.keys() == after.keys() and
                all(after[key] - before[key] >= 3 for key in before)):
            break
        if time.monotonic() >= deadline:
            raise RuntimeError(f"Expected at least 3 packets per P1 rule. Before={before}, after={after}")
        time.sleep(0.25)
    if misplaced or misses != switches:
        raise RuntimeError(f"Final flow tables changed unexpectedly: ICMP outside P1={sorted(misplaced)}, "
                           f"table misses={sorted(misses)}")
    for key in sorted(before):
        print(f"{key[0]} {key[1]} cookie=0x11 packets: {before[key]} -> {after[key]} "
              f"(+{after[key] - before[key]})")
    print("No ICMP forwarding rules on s3, s4 or s5.")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--topology", type=Path,
                        default=Path(__file__).resolve().parents[1] / "topology/topology.py",
                        help="Asma's topology.py, with its adjacent project config directory")
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("Run with sudo and the project Python interpreter.")
    if not args.topology.is_file():
        parser.error(f"Missing {args.topology}. Use --topology to select Asma's checkout.")
    from mininet.net import Mininet, VERSION
    from mininet.node import OVSSwitch, RemoteController
    from mininet.link import TCLink

    module = runpy.run_path(str(args.topology.resolve()))
    config = module["load_config"]()
    topology = module["Group5Topo"](cfg=config)
    existing = set(command("ovs-vsctl", "list-br").splitlines())
    clashes = existing.intersection(topology.switches())
    if clashes:
        raise RuntimeError(f"Existing project bridges: {', '.join(sorted(clashes))}. Stop that topology first.")
    try:
        osken_version = version("os-ken")
    except PackageNotFoundError:
        osken_version = "unavailable in verifier interpreter"
    ovs_version = command("ovs-ofctl", "--version").splitlines()[0]
    print(f"Local packages: Python {platform.python_version()}, OS-Ken {osken_version}, "
          f"Mininet {VERSION}, {ovs_version}", flush=True)
    remote = config["controller"]
    net = Mininet(topo=topology, switch=OVSSwitch, link=TCLink, controller=None, build=False)
    try:
        net.addController(remote["name"], controller=RemoteController,
                          ip=remote["ip"], port=remote["openflow_port"])
        net.build()
        net.start()
        verify(net, config)
    finally:
        net.stop()
    print("PASS: six controller connections and bidirectional P1 forwarding verified.")


if __name__ == "__main__":
    try:
        main()
    except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
        sys.exit(f"FAIL: {exc}")
