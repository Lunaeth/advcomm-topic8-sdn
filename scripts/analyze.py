#!/usr/bin/env python3
"""Reduce genuine run evidence into time series, per-trial metrics and repeat summaries."""

import argparse
import bisect
import csv
import json
import math
import statistics
import sys
from collections import defaultdict
from dataclasses import dataclass
from pathlib import Path


CLASSES = ("interactive", "bulk", "sensor")
METRICS = ("goodput_mbps", "loss_pct", "p50_rtt_ms", "p95_rtt_ms")


def load(path):
    return json.loads(path.read_text(encoding="utf-8"))


def write_csv(path, rows):
    with path.open("w", encoding="utf-8", newline="") as stream:
        if rows:
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            writer.writeheader()
            writer.writerows(rows)


def number(raw):
    return float(raw) if raw not in ("", None) else None


@dataclass
class Packet:
    sent: float
    received: float | None
    size: int
    rtt: float | None
    lost: int | None
    branch: str | None = None


class Packets:
    def __init__(self, entries):
        self.rows = sorted(entries, key=lambda p: p.sent)
        self.timestamps = [p.sent for p in self.rows]
        receipts = sorted((p.received, p.size) for p in self.rows if p.received is not None)
        self.rx_times = [t for t, _ in receipts]
        self.rx_sizes = [size for _, size in receipts]

    def sent_between(self, a, b):
        return self.rows[bisect.bisect_left(self.timestamps, a):bisect.bisect_left(self.timestamps, b)]

    def bytes_between(self, a, b):
        return sum(self.rx_sizes[bisect.bisect_left(self.rx_times, a):bisect.bisect_left(self.rx_times, b)])


def packets_from(path, loss_field, branch=None):
    with path.open(newline="", encoding="utf-8") as stream:
        for row in csv.DictReader(stream):
            rx = row["recv_mono_ns"]
            loss = row[loss_field]
            yield Packet(int(row["send_mono_ns"]) / 1e9, int(rx) / 1e9 if rx else None,
                         int(row["payload_bytes"]), number(row["rtt_ms"]), int(loss) if loss else None, branch)


def percentile(values, q):
    return values[math.ceil(len(values) * q) - 1] if values else None


class Run:
    def __init__(self, path):
        self.path = path
        self.manifest = load(path / "manifest.json")
        self.origin = self.manifest["start_mono_s"]
        self.duration = self.manifest["duration_s"]
        self.mode, self.case = self.manifest["mode"], self.manifest["scenario"]
        self.packets = {"interactive": Packets(packets_from(path / "interactive.csv", "lost")),
                        "sensor": Packets(packets_from(path / "sensor/sensor.csv", "lost"))}
        with (path / "bulk/bulk.csv").open(newline="") as stream:
            self.intervals = [(float(r["mono_ts"]), float(r["interval_s"]), int(r["payload_bytes"]))
                              for r in csv.DictReader(stream)]
        self.routes = []
        first = path / "initial_routes.json"
        if first.exists():
            self.routes.append(load(first))
        self.routes.extend(json.loads(line) for line in (path / "routes.jsonl").read_text().splitlines())
        # The controller snapshot time identifies the actual observation of installed assignments.
        ordered = sorted((r for r in self.routes if r.get("controller_ts") is not None),
                         key=lambda r: r["controller_ts"])
        route_times = [r["controller_ts"] for r in ordered]
        selected = {"bulk": [], "sensor": []}
        for file in sorted((path / "probes").glob("probes_P*.csv")):
            branch = file.stem.split("_")[-1]
            for probe in packets_from(file, "forward_lost", branch):
                index = bisect.bisect_right(route_times, probe.sent) - 1
                if index >= 0:
                    for cls in selected:
                        if ordered[index]["confirmed"].get(cls) == branch:
                            selected[cls].append(probe)
        self.companions = {cls: Packets(data) for cls, data in selected.items()}

    def metrics(self, cls, start_s, stop_s):
        a, b = self.origin + start_s, self.origin + stop_s
        dt = stop_s - start_s
        data = self.packets[cls].sent_between(a, b) if cls in self.packets else []
        path_data = self.companions[cls].sent_between(a, b) if cls in self.companions else []
        loss_rows = path_data if cls == "bulk" else data
        loss = loss_events = None
        if loss_rows and all(p.lost is not None for p in loss_rows):
            loss_events = sum(p.lost for p in loss_rows)
            loss = 100 * loss_events / len(loss_rows)
        rtt_rows = data if cls == "interactive" else path_data
        rtts = sorted(p.rtt for p in rtt_rows if p.rtt is not None)
        covered = None
        if cls == "bulk":
            # Prorate only boundary-crossing iperf3 receiver intervals; keep their coverage.
            size, covered = 0.0, 0.0
            for end, duration, count in self.intervals:
                overlap = max(0.0, min(b, end) - max(a, end - duration))
                covered += overlap
                size += count * overlap / duration
            goodput = size * 8 / dt / 1e6 if covered else None
        else:
            # Include payloads arriving inside this window, even if sent just before it.
            goodput = self.packets[cls].bytes_between(a, b) * 8 / dt / 1e6
        return {"goodput_mbps": goodput, "loss_pct": loss, "p50_rtt_ms": percentile(rtts, 0.50),
                "p95_rtt_ms": percentile(rtts, 0.95), "rtt_samples": len(rtts),
                "loss_samples": len(loss_rows), "loss_events": loss_events, "receiver_coverage_s": covered,
                "goodput_source": {"interactive": "echo payload at h1", "bulk": "iperf3 receiver at h5",
                                   "sensor": "unique UDP bytes at h6"}[cls],
                "companion_branches": ",".join(sorted({p.branch for p in path_data})),
                "loss_source": {"interactive": "application echo", "sensor": "forward UDP ledger",
                                "bulk": "same-path forward probe"}[cls],
                "rtt_source": "application echo" if cls == "interactive" else "same-path probe"}

    def windows(self):
        if self.case == "steady":
            return [("steady", self.manifest.get("warmup_s", 10), self.duration)]
        if self.case == "infeasible":
            return [("baseline", 1, 10), ("override", 11, self.duration)]
        if self.case == "smoke":
            return [("smoke", 0, self.duration)]
        return [("baseline", 10, 30), ("transition", 30, 38), ("degraded_link", 38, 60),
                ("recovery", 65, self.duration)]


def aggregate(trials):
    groups = defaultdict(list)
    keys = ("scenario", "mode", "window", "class_id")
    for row in trials:
        groups[tuple(row[k] for k in keys)].append(row)
    result = []
    for key, group in sorted(groups.items()):
        item = {**dict(zip(keys, key)), "runs": len(group)}
        for metric in METRICS:
            vals = [row[metric] for row in group if row[metric] is not None]
            item[metric + "_n"] = len(vals)
            item[metric + "_mean"] = statistics.mean(vals) if vals else None
            item[metric + "_sd"] = statistics.stdev(vals) if len(vals) > 1 else None
        result.append(item)
    return result


def plot_delay_series(out, rows, checks, marker):
    """Compare one-second service measurements with confirmed controller observations."""
    from matplotlib import pyplot as plt

    panels = (("interactive", "p95_rtt_ms", "Interactive echo p95 RTT (ms)"),
              ("bulk", "goodput_mbps", "Bulk receiver goodput (Mbps)"),
              ("sensor", "loss_pct", "Sensor forward loss (%)"))
    styles = {"B0": ("Single path", "#ae5519", "-"),
              "B1": ("Fixed split", "#1d5993", "-"),
              "B2": ("Adaptive", "#06705f", (0, (4, 2)))}
    modes = sorted({row["mode"] for row in rows})
    fig, axes = plt.subplots(3, 1, figsize=(11, 7.8), sharex=True)
    fig.subplots_adjust(left=0.095, right=0.98, bottom=0.145, top=0.758, hspace=0.54)
    fig.text(0.095, 0.956, "Application performance during a core-link delay change",
             fontsize=19, weight="semibold", color="#172c3a")
    fig.text(0.095, 0.915, "Each point is the mean of the per-run metric for a one-second interval.",
             fontsize=10.5, color="#425664")
    duration = max(row["to_s"] for row in rows)
    for ax, (cls, metric, title) in zip(axes, panels):
        ax.set_title(title, fontsize=11, loc="left", pad=7, weight="semibold", color="#172c3a")
        ax.axvspan(30, 60, color="#edf2f7", zorder=0)
        for t in (30, 60):
            ax.axvline(t, color="#71808b", lw=0.9, ls="--", zorder=1)
        if marker is not None:
            ax.axvline(marker[1], color=styles["B2"][1], lw=1.2, ls=":", zorder=2)
        for mode in modes:
            selected = [row for row in rows if row["mode"] == mode and row["class_id"] == cls]
            n = len({row["run"] for row in selected})
            bins = defaultdict(list)
            for row in selected:
                if row[metric] is not None:
                    bins[(row["from_s"] + row["to_s"]) / 2].append(row[metric])
            name, color, line = styles[mode]
            xs = sorted(bins)
            ax.plot(xs, [statistics.mean(bins[t]) for t in xs], color=color, ls=line,
                    lw=1.7, label=f"{mode}  {name} (n={n})", zorder=3)
        ax.grid(axis="y", color="#dbe3e8", lw=0.7)
        ax.spines[["top", "right"]].set_visible(False)
        for spine in ("left", "bottom"):
            ax.spines[spine].set_color("#a6b1b9")
        ax.tick_params(length=3, colors="#435762", labelsize=9)
    axes[-1].set(xlim=(0, duration), xlabel="Time since workload launch (s)")
    fig.legend(*axes[0].get_legend_handles_labels(), loc="upper left", ncol=3,
               bbox_to_anchor=(0.089, 0.885), frameon=False, fontsize=10)
    ax = axes[0]
    # The shaded interval uses the schedule. The dotted line uses one observed controller poll.
    for t, label, align in ((30, "30 s   Delay raised", "right"),
                            (60, "60 s   Delay restored", "left")):
        ax.text(t, 1.215, label, transform=ax.get_xaxis_transform(),
                ha=align, va="bottom", fontsize=9, color="#435762")
    if marker is not None:
        run_id, observed_at = marker
        ax.text(observed_at, 1.04, f"B2 confirmed on P4 · {run_id} · {observed_at:.2f} s",
                transform=ax.get_xaxis_transform(), fontsize=9, color=styles["B2"][1])
    waits = [row["first_observed_P4_after_injection_s"] for row in checks
             if row.get("first_observed_P4_after_injection_s") is not None]
    if waits:
        elapsed = f"{min(waits):.2f}–{max(waits):.2f}" if len(waits) > 1 else f"{waits[0]:.2f}"
        fig.text(0.095, 0.041,
                 f"The first controller poll showing B2 interactive on P4 occurred {elapsed} s "
                 f"after link-change readback (n={len(waits)}).", fontsize=10, color=styles["B2"][1])
    fig.savefig(out / "time_series_delay.png", dpi=200, facecolor="white")
    plt.close(fig)


def representative_p4(checks):
    """Locate one measured P4 observation on the same time axis as the workload."""
    for row in checks:
        wait = row.get("first_observed_P4_after_injection_s")
        if wait is not None:
            run = Path(row["run"])
            event = json.loads((run / "events.jsonl").read_text().splitlines()[0])
            readback = event["evidence"]["mono_ts"] - load(run / "manifest.json")["start_mono_s"]
            return run.name, readback + wait
    return None


def plots(out, timeline, summary, checks=()):
    import matplotlib
    matplotlib.use("Agg")
    from matplotlib import pyplot as plt

    panels = (("interactive", "p95_rtt_ms", "Interactive p95 RTT (ms)"),
              ("bulk", "goodput_mbps", "Bulk goodput (Mbps)"),
              ("sensor", "loss_pct", "Sensor forward loss (%)"))
    colors = {"B0": "#8a523b", "B1": "#256477", "B2": "#236647", "LOCAL": "#475569"}
    for case in sorted({r["scenario"] for r in timeline}):
        rows = [r for r in timeline if r["scenario"] == case]
        modes = sorted({r["mode"] for r in rows})
        if case == "delay":
            delay_checks = [r for r in checks if r["scenario"] == "delay" and r["mode"] == "B2"]
            plot_delay_series(out, rows, delay_checks, representative_p4(delay_checks))
        else:
            fig, axes = plt.subplots(3, 1, figsize=(9, 7), sharex=True, layout="constrained")
            for ax, (cls, metric, ylabel) in zip(axes, panels):
                for mode in modes:
                    bins = defaultdict(list)
                    for row in rows:
                        if row["mode"] == mode and row["class_id"] == cls and row[metric] is not None:
                            bins[row["from_s"]].append(row[metric])
                    xs = sorted(bins)
                    if xs:
                        ax.plot(xs, [statistics.mean(bins[x]) for x in xs], label=mode, color=colors[mode])
                if case in ("bandwidth", "loss"):
                    for x in (30, 60):
                        ax.axvline(x, linestyle="--", linewidth=0.9, color="#77818b")
                ax.set_ylabel(ylabel)
                ax.grid(alpha=0.2)
            axes[0].legend()
            axes[-1].set_xlabel("Seconds since workload launch")
            fig.suptitle(f"{case.capitalize()} scenario")
            fig.savefig(out / f"time_series_{case}.png", dpi=160)
            plt.close(fig)
        window = "steady" if case == "steady" else "degraded_link"
        candidates = [r for r in summary if r["scenario"] == case and r["window"] == window]
        if len(modes) < 2 or not candidates:
            continue
        fig, axes = plt.subplots(1, 3, figsize=(10, 3.7), layout="constrained")
        for ax, (cls, metric, ylabel) in zip(axes, panels):
            st = [r for r in candidates if r["class_id"] == cls and r[metric + "_mean"] is not None]
            for ix, item in enumerate(st):
                mean, sd = item[metric + "_mean"], item[metric + "_sd"]
                ax.bar(ix, mean, color=colors[item["mode"]])
                if sd is not None:
                    ax.errorbar(ix, mean, yerr=sd, color="#263238", capsize=4)
            ax.set_xticks(range(len(st)), [f"{r['mode']}\nn={r[metric + '_n']}" for r in st])
            ax.set_ylabel(ylabel)
        fig.suptitle(f"{case.capitalize()} / {window.replace('_', ' ')}")
        fig.savefig(out / f"compare_{case}.png", dpi=160)
        plt.close(fig)


def display_queue_drops(path, warmup):
    labels = ("before", f"t{warmup:g}", "after")
    paths = [path / f"qdiscs-{label}.json" for label in labels]
    if not all(p.is_file() for p in paths):
        return
    readings = []
    for file in paths:
        snapshot = load(file)
        # A parent qdisc may also count its child's drops. Compare only netem leaves.
        counts = {(q["dev"], q["handle"]): q["drops"] for q in snapshot.get("qdiscs", [])
                  if q.get("kind") == "netem" and "drops" in q}
        if not counts:
            print(f"Netem drop counters unavailable in {file.name}: "
                  + snapshot.get("error", "no netem leaf with drop statistics"))
            return
        readings.append(counts)
    for i, (a, b) in enumerate(zip(readings, readings[1:])):
        if a.keys() != b.keys() or any(b[k] < a[k] for k in a):
            print(f"Netem queues changed or counters reset between {labels[i]} and {labels[i + 1]}.")
            continue
        deltas = [f"{dev} +{b[dev, handle] - a[dev, handle]}" for dev, handle in sorted(b)
                  if b[dev, handle] > a[dev, handle]]
        print(f"Switch netem drops {labels[i]} -> {labels[i + 1]}: " + (", ".join(deltas) or "0"))


def display_steady(run, trials, check):
    """Print the three graded application metrics together with their measured routes."""
    pings = run.manifest["pingall"]
    start, end = trials[0]["from_s"], trials[0]["to_s"]
    print(f"Steady window {start:g}-{end:g} s. "
          f"Ping {pings['sent'] - pings['failed']}/{pings['sent']}.")
    policies = {c["class_id"]: c for c in load(run.path / "policies.json")["classes"]}
    metrics = {"interactive": ("p95_rtt_ms", "echo p95 RTT", "ms", "<=", "max_p95_rtt_ms"),
               "bulk": ("goodput_mbps", "h5 receiver goodput", "Mbps", ">=", "min_goodput_mbps"),
               "sensor": ("loss_pct", "forward UDP loss", "%", "<=", "max_loss_pct")}
    for row in trials:
        cls = row["class_id"]
        key, label, unit, sign, target = metrics[cls]
        value = "unavailable" if row[key] is None else f"{row[key]:.3f}"
        branches = "/".join(check["confirmed_during_measurement"][cls]) or "unobserved"
        extra = ""
        if cls == "sensor" and row["loss_events"] is not None:
            extra = f", {row['loss_events']}/{row['loss_samples']} lost"
        print(f"{cls} ({branches}): {label} {value} {unit} (target {sign} {policies[cls][target]:g} {unit}){extra}")
    for cls in ("interactive", "sensor"):
        packets = run.packets[cls].sent_between(run.origin + start, run.origin + end)
        # Include both window edges so a pause that crosses a boundary remains visible.
        times = [run.origin + start, *(packet.sent for packet in packets), run.origin + end]
        gap_ms = 1000 * max(b - a for a, b in zip(times, times[1:]))
        print(f"{cls} UDP sender: {len(packets) / (end - start):.1f} packets/s, "
              f"longest gap in the measurement window {gap_ms:.1f} ms.")
    client_report = run.path / "bulk/client.json"
    if client_report.is_file():
        end = load(client_report).get("end", {})
        cpu = end.get("cpu_utilization_percent", {}).get("host_total")
        retransmits = end.get("sum_sent", {}).get("retransmits")
        if cpu is not None and retransmits is not None:
            print(f"Whole iperf3 session: sender CPU {cpu:.1f}% of one core, "
                  f"TCP retransmissions {retransmits}.")
    display_queue_drops(run.path, trials[0]["from_s"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("inputs", nargs="+", type=Path, help="Run directories or parents of repeated runs.")
    parser.add_argument("--out", required=True, type=Path)
    parser.add_argument("--no-plots", action="store_true")
    args = parser.parse_args()
    paths = sorted({p.resolve() for folder in args.inputs for p in folder.rglob("manifest.json")})
    missing = [p for p in paths if load(p).get("state") != "collected"]
    paths = [p for p in paths if p not in missing]
    if not paths:
        parser.error("No collected run manifests were found.")
    trials, timeline, checks = [], [], []
    from experiment_checks import evaluate
    for path in paths:
        run = Run(path.parent)
        common = {"run": str(run.path), "scenario": run.case, "mode": run.mode}
        trial = []
        for name, a, b in run.windows():
            for cls in CLASSES:
                trial.append({**common, "window": name, "from_s": a, "to_s": b, "class_id": cls,
                              **run.metrics(cls, a, b)})
        trials.extend(trial)
        check = {**common, **evaluate(run, trial)}
        checks.append(check)
        if run.case == "steady":
            display_steady(run, trial, check)
        if check.get("gates"):
            failed = [k for k, passed in check["gates"].items() if not passed]
            if failed:
                print("Checks needing review: " + ", ".join(failed))
        print(f"{check['mode']} {check['scenario']}: {check['verdict']}")
        for a in range(math.ceil(run.duration)):
            b = min(a + 1, run.duration)
            for cls in CLASSES:
                timeline.append({**common, "from_s": a, "to_s": b, "class_id": cls, **run.metrics(cls, a, b)})
    args.out.mkdir(parents=True, exist_ok=True)
    summary = aggregate(trials)
    write_csv(args.out / "trial_metrics.csv", trials)
    write_csv(args.out / "time_series.csv", timeline)
    write_csv(args.out / "summary_metrics.csv", summary)
    steady = [row for row in summary if row["scenario"] == "steady"]
    if steady:
        write_csv(args.out / "summary_steady.csv", steady)
    (args.out / "checks.json").write_text(json.dumps({"runs": checks, "uncollected": [str(p.parent) for p in missing]},
                                                    indent=2, allow_nan=False) + "\n")
    if not args.no_plots:
        plots(args.out, timeline, summary, checks)
    print(f"Analysis: {args.out.resolve()}")
    return 0 if not missing and all(c["verdict"] in ("PASS", "LOCAL WORKLOADS PASS") for c in checks) else 1


if __name__ == "__main__":
    try:
        sys.exit(main())
    except (OSError, ValueError, KeyError) as error:
        sys.exit(f"Analysis failed: {error}")
