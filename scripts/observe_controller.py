"""Record Qingyuan's switch-counter evidence alongside the integrated runner.

Run on the same VM before the experiment. The given run root may be created
later by run_experiments.py. Stop with Ctrl-C after the last repetition.
"""

import argparse
import json
import subprocess
import time
from pathlib import Path


def append(path, row):
    with path.open("a", encoding="utf-8") as stream:
        stream.write(json.dumps(row, separators=(",", ":")) + "\n")


def port_dump(folder, marker):
    # The runner has finished collecting the checkpoint flows when it writes
    # qdiscs-LABEL.json. Record our actual later times for all four reads.
    checkpoint = marker.stem.removeprefix("qdiscs-")
    runner_ts = json.loads(marker.read_text())["mono_ts"]
    if not 0 <= time.monotonic() - runner_ts < 3:
        return
    for switch in ("s2", "s3", "s4", "s5"):
        row = dict(checkpoint=checkpoint, switch=switch, preceding_qdisc_mono_ts=runner_ts,
                   started_mono_ts=time.monotonic())
        try:
            result = subprocess.run(["ovs-ofctl", "-O", "OpenFlow13", "--no-names",
                                     "dump-ports", switch], capture_output=True,
                                    text=True, timeout=2, check=True)
            row["dump"] = result.stdout
        except (OSError, subprocess.SubprocessError) as error:
            row["error"] = str(error)
        row["completed_mono_ts"] = time.monotonic()
        append(folder / "controller-ovs-ports.jsonl", row)


def observe(root, duration):
    seen_ts = {}
    seen_markers = set()
    end = time.monotonic() + duration if duration is not None else float("inf")
    while time.monotonic() < end:
        for source in root.glob("**/controller_snapshot.json"):
            folder = source.parent
            try:
                manifest = json.loads((folder / "manifest.json").read_text())
                if manifest["state"] != "running":
                    continue
                snap = json.loads(source.read_text())
                ts = snap["mono_ts"]
                if not 0 <= time.monotonic() - ts < 3:
                    continue
                if ts != seen_ts.get(folder):
                    seen_ts[folder] = ts
                    append(folder / "controller-port-samples.jsonl", dict(
                        snapshot_mono_ts=ts, read_mono_ts=time.monotonic(),
                        assignments=snap.get("assignments"), migration=snap.get("migration"),
                        ports=[p for p in snap["port_counters"] if 2 <= p["dpid"] <= 5
                               and p["port"] in (1, 2)]))
                for marker in sorted(folder.glob("qdiscs-*.json")):
                    if marker not in seen_markers:
                        port_dump(folder, marker)
                        seen_markers.add(marker)
            except (FileNotFoundError, json.JSONDecodeError):
                # Runner manifests and qdisc markers can still be open for writing.
                continue
        time.sleep(0.3)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run_root", type=Path)
    parser.add_argument("--duration", type=float, help="Optional maximum collection time in seconds.")
    args = parser.parse_args()
    try:
        observe(args.run_root.resolve(), args.duration)
    except KeyboardInterrupt:
        pass
