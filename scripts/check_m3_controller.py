#!/usr/bin/env python3
"""Run one locally requested P1-to-P4 move on the six-switch topology."""

import argparse
from contextlib import ExitStack
import json
import os
from pathlib import Path
import re
import runpy
import select
import shutil
import socket
import subprocess
import sys
import tempfile
import time

import check_m2_controller as m2


def echo_client(proto, address, port):
    """Continuously record small application echoes until the driver closes stdin."""
    kind = socket.SOCK_DGRAM if proto == "udp" else socket.SOCK_STREAM
    seq = 0
    while not select.select([sys.stdin], [], [], 0)[0]:
        started = time.monotonic()
        message = f"{port} check {seq}\n".encode()
        echoed = False
        with socket.socket(socket.AF_INET, kind) as sock:
            sock.settimeout(0.5)
            try:
                sock.connect((address, port))
                sock.sendall(message)
                reply = sock.recv(128) if proto == "udp" else sock.makefile("rb").readline(128)
                echoed = reply == message
            except OSError:
                pass
        print(json.dumps([started, time.monotonic(), echoed]), flush=True)
        seq += 1
        time.sleep(0.06)


def stop(child):
    if child.poll() is None:
        child.terminate()
    try:
        child.wait(timeout=4)
    except subprocess.TimeoutExpired:
        child.kill()
        child.wait()


def wait_counts(net, specs, cfg, previous=None):
    deadline = time.monotonic() + 50
    while True:
        try:
            tables = m2.read_tables({sw.name for sw in net.switches})
            counts = m2.route_counts(tables, specs, cfg, "B1")
            if previous is None or all(counts[k] > n for k, n in previous.items()):
                return tables, counts
            reason = "waiting for packet counters"
        except ValueError as exc:
            reason = str(exc)
        if time.monotonic() >= deadline:
            raise RuntimeError(reason)
        time.sleep(0.15)


def check_barriers(status):
    if status.get("phase") != "complete":
        raise RuntimeError(f"Migration did not complete: {status}")
    if (status["class_id"], status["old_branch"], status["new_branch"]) != ("interactive", "P1", "P4"):
        raise RuntimeError(f"Unexpected transaction: {status}")
    events = status["events"]
    stages = ["stage", "switch_ingress", "drain", "cleanup", "complete"]
    times = {e["phase"]: e["mono_ts"] for e in events if e["phase"] in stages}
    if (not all(s in times for s in stages)
            or [times[p] for p in stages] != sorted(times[p] for p in stages)
            or times["cleanup"] - times["drain"] < 1.0):
        raise RuntimeError(f"Missing, misordered or shortened drain stages: {times}")
    # For a P1-to-P4 move, s5 is on the new branch and s2 is on the old one. Each phase expects replies from the switches it touched.
    for step, next_step, expected in [("stage", "switch_ingress", {1, 5, 6}),
                                      ("switch_ingress", "drain", {1, 6}),
                                      ("cleanup", "complete", {1, 2, 6})]:
        replies = [e for e in events if e["phase"] == "barrier_reply" and e["step"] == step]
        requests = {(e["dpid"], e["xid"]): e["mono_ts"] for e in events
                    if e["phase"] == "barrier_request" and e["step"] == step}
        dpids = {e["dpid"] for e in replies}
        keys = {(e["dpid"], e["xid"]) for e in replies}
        if (dpids != expected or len(replies) != len(expected)
                or keys != set(requests) or any(
                    not times[step] <= requests[e["dpid"], e["xid"]] <= e["mono_ts"] <= times[next_step]
                    for e in replies)):
            raise RuntimeError(f"Unexpected barrier acknowledgements during {step}: {replies}")
        sent = [e for e in events if e["phase"] == "rule_install_sent" and e["step"] == step]
        confirmed = [e for e in events if e["phase"] == "barrier_confirmed" and e["step"] == step]
        if (len(sent) != 1 or len(confirmed) != 1 or sent[0]["partial"] or sent[0]["count"] < 1
                or not times[step] <= sent[0]["mono_ts"] <= min(e["mono_ts"] for e in replies)
                or not max(e["mono_ts"] for e in replies) <= confirmed[0]["mono_ts"] <= times[next_step]):
            raise RuntimeError(f"Missing or misordered install/confirmation timestamps for {step}")
    return times


def persistent_rule_ages(tables):
    """Use rule lifetime to distinguish unrelated rules persisting from a delete/reinstall."""
    ages = {}
    for sw, table in tables.items():
        for line in table.splitlines():
            if not re.search(r"cookie=0x(?:2[1-4]|3[23]),", line):
                continue
            match = re.search(r"priority=.+$", line)
            ages[sw, match[0]] = float(re.search(r"duration=([\d.]+)s", line)[1])
    return ages


def flow_test(net, cfg, policies, scratch, evidence, controller):
    baseline = m2.planned_tests(policies, "B1")
    moved = dict(baseline)
    moved["interactive"] = (*baseline["interactive"][:-1], "P4")
    _, empty = wait_counts(net, baseline, cfg)
    clients = {}
    with ExitStack() as resources:
        for name, (src, dst, proto, port, _, _) in baseline.items():
            server = net[dst].popen([sys.executable, m2.__file__, "_serve", proto, str(port)],
                                    stdout=subprocess.PIPE, text=True)
            resources.callback(stop, server)
            m2.ready(server)
            records = resources.enter_context((scratch / f"{name}.jsonl").open("w"))
            child = net[src].popen([sys.executable, __file__, "_client", proto, net[dst].IP(), str(port)],
                                   stdin=subprocess.PIPE, stdout=records, text=True)
            resources.callback(stop, child)
            clients[name] = child
        old_tables, before = wait_counts(net, baseline, cfg, empty)
        before_end = time.monotonic()
        (scratch / "move").touch(exist_ok=False)
        deadline = before_end + 25
        while not (scratch / "transaction.json").is_file():
            if controller.poll() is not None or time.monotonic() >= deadline:
                raise RuntimeError("No completed controller transaction; inspect controller.log")
            time.sleep(0.1)
        status = json.loads((scratch / "transaction.json").read_text())
        times = check_barriers(status)
        _, first = wait_counts(net, moved, cfg)
        # Sample again after positive traffic on the new s5 rules, not just after installation.
        after_start = time.monotonic()
        new_tables, after = wait_counts(net, moved, cfg, first)
        for child in clients.values():
            child.stdin.close()
        for child in clients.values():
            if child.wait(timeout=4):
                raise RuntimeError("A service client failed")

    old_ages = persistent_rule_ages(old_tables)
    new_ages = persistent_rule_ages(new_tables)
    if old_ages.keys() != new_ages.keys() or any(
            new_ages[k] - old_ages[k] + 0.05 < after_start - before_end for k in old_ages):
        raise RuntimeError("A pinned probe, bulk or sensor rule was replaced")
    for key in before:
        if key[0] != "interactive" and after[key] <= before[key]:
            raise RuntimeError(f"Unchanged rule {key} did not carry traffic")
    echoes = {}
    for name in baseline:
        records = [json.loads(line) for line in (scratch / f"{name}.jsonl").read_text().splitlines()]
        during = [(start, end, ok) for start, end, ok in records
                  if times["stage"] <= start and end <= times["complete"]]
        successes = [(start, end) for start, end, ok in during if ok]
        completions = [end for _, end, ok in records if ok]
        gaps = [b - a for a, b in zip(completions, completions[1:])
                if a <= times["complete"] and b >= times["stage"]]
        echoes[name] = dict(during_move=len(during), echoed_during_move=len(successes),
                            max_echo_rtt_ms=max((1000 * (b - a) for a, b in successes), default=None),
                            max_completion_gap_ms=max((1000 * gap for gap in gaps), default=None))
        if not successes or (name in ("bulk", "sensor") and len(successes) != len(during)):
            raise RuntimeError(f"{name} had insufficient echoes across the move: {echoes[name]}")
    for label, tables in (("before", old_tables), ("after", new_tables)):
        m2.save(evidence, f"flows-{label}.txt", "\n".join(f"[{s}]\n{t}" for s, t in tables.items()))
    deltas = [{"service": name, "switch": switch, "direction": direction,
               "packets": after[name, switch, direction] - first[name, switch, direction]}
              for name, switch, direction in sorted(first)]
    old_cookie = baseline["interactive"][4]
    remaining_old_rules = sum(f"cookie={old_cookie}," in line for line in new_tables["s2"].splitlines())
    summary = dict(test="Fixture-selected interactive P1 to P4", echoes=echoes, stages=times,
                   s2_interactive_before={k[2]: n for k, n in before.items() if k[:2] == ("interactive", "s2")},
                   s2_interactive_after_rules=remaining_old_rules, post_move_packet_deltas=deltas)
    m2.save(evidence, "summary.json", json.dumps(summary, indent=2))
    print(f"Old s2 interactive rules after drain: {remaining_old_rules}; "
          f"s5 packet growth: {[row['packets'] for row in deltas if row['service'] == 'interactive' and row['switch'] == 's5']}")
    print(f"Barrier replies: 8; drain: {times['cleanup'] - times['drain']:.3f} s.")
    print("Echoes during the move:", json.dumps(echoes))


def main():
    from mininet.link import TCLink
    from mininet.net import Mininet
    from mininet.node import OVSSwitch, RemoteController

    root = Path(__file__).resolve().parents[1]
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--topology", type=Path, default=root / "topology/topology.py")
    parser.add_argument("--evidence", type=Path, help="New directory for controller log, flows and timestamps")
    args = parser.parse_args()
    if os.geteuid() != 0:
        parser.error("Use sudo with the project Python interpreter.")
    module = runpy.run_path(str(args.topology.resolve()))
    cfg = module["load_config"]()
    topo = module["Group5Topo"](cfg=cfg)
    if set(topo.switches()).intersection(subprocess.check_output(["ovs-vsctl", "list-br"], text=True).splitlines()):
        raise RuntimeError("A project bridge already exists; finish the running topology first")
    remote = cfg["controller"]
    address = (remote["ip"], remote["openflow_port"])
    if address[0] != "127.0.0.1":
        raise RuntimeError("This fixture requires the project loopback controller address")
    with socket.socket() as guard:
        guard.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        guard.bind(address)
    policies = json.loads((root / "config/policies.json").read_text())
    if args.evidence:
        args.evidence.mkdir(parents=True, exist_ok=False)
    with tempfile.TemporaryDirectory(prefix="acn-m3-") as directory, ExitStack() as resources:
        scratch = Path(directory)
        env = dict(os.environ, ACN_M3_FIXTURE_DIR=directory,
                   PYTHONPATH=os.pathsep.join([str(root), os.environ.get("PYTHONPATH", "")]))
        env.pop("ACN_TOPOLOGY_SNAPSHOT", None)
        env.pop("ACN_FIXED_BASELINE", None)
        log = resources.enter_context((scratch / "controller.log").open("w"))
        proc = subprocess.Popen([sys.executable, "-m", "os_ken.cmd.manager", "--observe-links",
                                 "--ofp-listen-host", address[0], "--ofp-tcp-listen-port", str(address[1]),
                                 str(Path(__file__).with_name("m3_fixture_controller.py").resolve())],
                                cwd=root, env=env, stdout=log, stderr=subprocess.STDOUT)
        resources.callback(stop, proc)
        net = Mininet(topo=topo, switch=OVSSwitch, link=TCLink, controller=None, build=False)
        try:
            net.addController(remote["name"], controller=RemoteController, ip=address[0], port=address[1])
            net.build()
            net.start()
            flow_test(net, cfg, policies, scratch, args.evidence, proc)
        finally:
            net.stop()
            stop(proc)
            if args.evidence:
                for path in scratch.iterdir():
                    if path.suffix in (".log", ".json", ".jsonl"):
                        shutil.copy2(path, args.evidence)
            elif proc.returncode and not (scratch / "transaction.json").exists():
                print((scratch / "controller.log").read_text()[-2800:], file=sys.stderr)
    print("PASS: one fixture-selected route change with OpenFlow barriers, drain and isolated forwarding")


if __name__ == "__main__":
    if sys.argv[1:2] == ["_client"]:
        echo_client(sys.argv[2], sys.argv[3], int(sys.argv[4]))
    else:
        try:
            main()
        except (KeyError, ValueError, RuntimeError, OSError, subprocess.SubprocessError) as exc:
            sys.exit(f"FAIL: {exc}")
