#!/usr/bin/env python3
"""Group 5 Topic 8 - runtime link changer (Asma).
Example: sudo python3 topology/link_control.py --link s1-s2 --delay 20ms
Changes bw / delay / loss with tc, reads the result back to verify,
logs the event, and tells the controller (POST /link-events)."""
import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import time
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.abspath(__file__))
CONFIG = os.path.join(HERE, "..", "config", "scenarios.json")
EVENT_LOG = os.path.join(HERE, "..", "results", "link_events.jsonl")
CONTROLLER_URL = "http://127.0.0.1:8080/link-events"
UNIT_MS = {"us": 0.001, "ms": 1.0, "s": 1000.0}
UNIT_MBPS = {"": 0.000001, "K": 0.001, "M": 1.0, "G": 1000.0}


def sh(cmd):
    r = subprocess.run(cmd, capture_output=True, text=True)
    if r.returncode != 0:
        raise RuntimeError("%s -> %s" % (" ".join(cmd), r.stderr.strip()))
    return r.stdout


def read_state(intf):
    """Read the real values back from the kernel (the source of truth)."""
    qdisc = sh(["tc", "qdisc", "show", "dev", intf])
    klass = sh(["tc", "class", "show", "dev", intf])
    state = {"bw_mbps": 0.0, "delay_ms": 0.0, "loss_pct": 0.0}
    m = re.search(r"rate ([\d.]+)([KMG]?)bit", klass)
    if m:
        state["bw_mbps"] = float(m.group(1)) * UNIT_MBPS[m.group(2)]
    for line in qdisc.splitlines():
        if "netem" in line:
            m = re.search(r"delay ([\d.]+)(us|ms|s)\b", line)
            if m:
                state["delay_ms"] = float(m.group(1)) * UNIT_MS[m.group(2)]
            m = re.search(r"loss ([\d.]+)%", line)
            if m:
                state["loss_pct"] = float(m.group(1))
    return state


# The HTB class sets the bandwidth ceiling. Its child netem queue applies delay and loss on egress.
def apply_tc(intf, want):
    sh(["tc", "class", "change", "dev", intf, "parent", "5:0", "classid",
        "5:1", "htb", "rate", "%gMbit" % want["bw_mbps"], "burst", "15k"])
    sh(["tc", "qdisc", "change", "dev", intf, "handle", "10:", "parent",
        "5:1", "netem", "limit", "100", "delay", "%gms" % want["delay_ms"],
        "loss", "%g%%" % want["loss_pct"]])


def matches(want, got):
    return (abs(want["bw_mbps"] - got["bw_mbps"]) <= 0.02 * want["bw_mbps"] + 0.01
            and abs(want["delay_ms"] - got["delay_ms"]) <= 0.05
            and abs(want["loss_pct"] - got["loss_pct"]) <= 0.01)


def find_link(cfg, name):
    for l in cfg["core_links"]:
        if name in (l["link_id"], l["v"] + "-" + l["u"]):
            return l
    ids = ", ".join(l["link_id"] for l in cfg["core_links"])
    sys.exit("Unknown link '%s'. Valid links: %s" % (name, ids))


def post_event(ev):
    req = urllib.request.Request(
        CONTROLLER_URL, data=json.dumps(ev).encode(),
        headers={"Content-Type": "application/json"}, method="POST")
    try:
        with urllib.request.urlopen(req, timeout=2) as r:
            return r.status
    except (urllib.error.URLError, OSError):
        return None


def main():
    p = argparse.ArgumentParser(description="Change a core link at runtime")
    p.add_argument("--link", required=True, help="e.g. s1-s2")
    p.add_argument("--bw", type=float, help="bandwidth in Mbps")
    p.add_argument("--delay", help="one-way delay, e.g. 20ms")
    p.add_argument("--loss", type=float, help="loss in percent")
    p.add_argument("--direction", choices=["both", "forward", "reverse"],
                   default="both")
    a = p.parse_args()
    if a.bw is None and a.delay is None and a.loss is None:
        p.error("give at least one of --bw, --delay, --loss")
    delay = float(a.delay.replace("ms", "")) if a.delay else None

    with open(CONFIG) as f:
        cfg = json.load(f)
    L = find_link(cfg, a.link)
    ifaces = {"forward": "%s-eth%d" % (L["u"], L["u_port"]),
              "reverse": "%s-eth%d" % (L["v"], L["v_port"])}
    chosen = ["forward", "reverse"] if a.direction == "both" else [a.direction]

    all_ok = True
    final = None
    try:
        # Both directions use separate egress interfaces. Preserve any shaping value the caller did not supply.
        for d in chosen:
            intf = ifaces[d]
            cur = read_state(intf)
            want = {
                "bw_mbps": a.bw if a.bw is not None else cur["bw_mbps"],
                "delay_ms": delay if delay is not None else cur["delay_ms"],
                "loss_pct": a.loss if a.loss is not None else cur["loss_pct"],
            }
            apply_tc(intf, want)
            got = read_state(intf)
            good = matches(want, got)
            all_ok = all_ok and good
            final = got
            print("%-9s %s: bw=%.1f Mbps delay=%.2f ms loss=%.2f%%  [%s]" % (
                d, intf, got["bw_mbps"], got["delay_ms"], got["loss_pct"],
                "VERIFIED" if good else "MISMATCH"))
    except RuntimeError as e:
        sys.exit("tc failed (is topology.py running, and are you using sudo?)\n"
                 + str(e))

    if not all_ok:
        sys.exit("Readback did not match the request - not notifying controller.")

    ev = {"link": L["link_id"], "direction": a.direction,
          "bw_mbps": round(final["bw_mbps"], 3),
          "delay_ms": round(final["delay_ms"], 3),
          "loss_pct": round(final["loss_pct"], 3),
          "mono_ts": time.monotonic(),
          "wall_time": datetime.datetime.now().astimezone()
                       .isoformat(timespec="milliseconds")}
    os.makedirs(os.path.dirname(EVENT_LOG), exist_ok=True)
    with open(EVENT_LOG, "a") as f:
        f.write(json.dumps(ev) + "\n")
    # Kernel readback and controller notification are separate checks. A failed POST leaves the local event on disk.
    status = post_event(ev)
    if status is None:
        print("Note: controller REST API not reachable yet (OK for now). Event logged.")
    else:
        print("Controller notified (HTTP %s)." % status)


if __name__ == "__main__":
    main()
