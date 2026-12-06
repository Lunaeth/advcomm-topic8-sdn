#!/usr/bin/env python3
"""Reduce genuine run evidence into time series, per-trial metrics and repeat summaries."""

# Parse run directories and the options for tables and plots.
import argparse
# Locate window boundaries in sorted timestamps without scanning every packet.
import bisect
# Read packet and interval logs and write the analysis tables.
import csv
# Decode manifests and route observations and encode the check results.
import json
# Round percentile ranks and the number of timeline bins upward.
import math
# Compute means and sample standard deviations across trials.
import statistics
# Propagate the analysis verdict as the command's exit status.
import sys
# Collect observations by class, time bin, or experiment settings.
from collections import defaultdict
# Generate the initializer for individual packet records.
from dataclasses import dataclass
# Locate evidence directories and construct output paths.
from pathlib import Path


# Process the same three traffic classes in each measurement window.
CLASSES = ("interactive", "bulk", "sensor")
# Summarize goodput, loss, and both RTT percentiles across repeated runs.
METRICS = ("goodput_mbps", "loss_pct", "p50_rtt_ms", "p95_rtt_ms")


# Read one JSON document from the evidence directory.
def load(path):
    # Decode the file as UTF-8 before parsing its JSON structure.
    return json.loads(path.read_text(encoding="utf-8"))


# Export a sequence of rows as one CSV table.
def write_csv(path, rows):
    # Let the CSV writer control record boundaries when opening the output file.
    with path.open("w", encoding="utf-8", newline="") as stream:
        # A nonempty result supplies the column names for the header.
        if rows:
            # Preserve the column order in the first result row.
            writer = csv.DictWriter(stream, fieldnames=list(rows[0]))
            # Write the names before exporting any measurements.
            writer.writeheader()
            # Serialize the remaining values using that header.
            writer.writerows(rows)


# Convert optional numeric fields read from packet CSVs.
def number(raw):
    # Preserve missing measurements so an absent sample stays distinct from zero.
    return float(raw) if raw not in ("", None) else None


# Generate a constructor for the fields in each normalized packet observation.
@dataclass
# Keep comparable fields from application logs and fixed-path probes.
class Packet:
    # Store the send instant in monotonic seconds for window selection.
    sent: float
    # Store the receive instant when the corresponding receipt is available.
    received: float | None
    # Record application payload bytes for receiver goodput.
    size: int
    # Keep the measured round-trip time in milliseconds when available.
    rtt: float | None
    # Keep the workload's loss flag, or an unknown outcome for incomplete evidence.
    lost: int | None
    # Identify a probe's fixed branch when the record comes from a path probe.
    branch: str | None = None


# Index packets two ways because loss uses sends and goodput uses receipts.
class Packets:
    # Build both indexes from the iterable of normalized packet observations.
    def __init__(self, entries):
        # Put packets in transmission order for send-based windows.
        self.rows = sorted(entries, key=lambda p: p.sent)
        # Keep a parallel list of send times for binary searches.
        self.timestamps = [p.sent for p in self.rows]
        # Select observed receipts and sort their payload sizes by arrival time.
        receipts = sorted((p.received, p.size) for p in self.rows if p.received is not None)
        # Use the arrival timestamps as the search index for receive windows.
        self.rx_times = [t for t, _ in receipts]
        # Keep each payload length aligned with the corresponding arrival.
        self.rx_sizes = [size for _, size in receipts]

    # Select packets sent at or after the start and before the end.
    def sent_between(self, a, b):
        # Slice between the two insertion points so adjacent windows do not share a send.
        return self.rows[bisect.bisect_left(self.timestamps, a):bisect.bisect_left(self.timestamps, b)]

    # Count received payload bytes within the same half-open window convention.
    def bytes_between(self, a, b):
        # Sum only the sizes whose receive timestamps fall inside the window.
        return sum(self.rx_sizes[bisect.bisect_left(self.rx_times, a):bisect.bisect_left(self.rx_times, b)])


# Convert one workload or probe CSV into normalized packet observations.
def packets_from(path, loss_field, branch=None):
    # Open the CSV as UTF-8 and let the CSV reader handle record endings.
    with path.open(newline="", encoding="utf-8") as stream:
        # Resolve each field by its logged column name.
        for row in csv.DictReader(stream):
            # Retain the raw receipt timestamp, which can be blank.
            rx = row["recv_mono_ns"]
            # Select the caller's loss column, such as echo loss or forward probe loss.
            loss = row[loss_field]
            # Convert nanoseconds to seconds and keep a missing receipt as unknown.
            yield Packet(int(row["send_mono_ns"]) / 1e9, int(rx) / 1e9 if rx else None,
                         # Attach payload size, optional RTT and loss, and the probe branch to this observation.
                         int(row["payload_bytes"]), number(row["rtt_ms"]), int(loss) if loss else None, branch)


# Find a nearest-rank percentile in an already sorted set of samples.
def percentile(values, q):
    # Convert the one-based rank to a list index, leaving empty samples undefined.
    return values[math.ceil(len(values) * q) - 1] if values else None


# Combine one experiment's manifest, application records, and path observations.
class Run:
    # Load the evidence needed to calculate multiple windows from the same trial.
    def __init__(self, path):
        # Keep the directory for later checks and optional diagnostics.
        self.path = path
        # Read the run settings and timing reference that were saved at collection.
        self.manifest = load(path / "manifest.json")
        # Align all measurement windows to the workload launch reference.
        self.origin = self.manifest["start_mono_s"]
        # Use the recorded duration as the end of the experiment timeline.
        self.duration = self.manifest["duration_s"]
        # Keep the forwarding mode and the scenario name as separate dimensions.
        self.mode, self.case = self.manifest["mode"], self.manifest["scenario"]
        # Index interactive echo receipts using the workload's echo-loss flag.
        self.packets = {"interactive": Packets(packets_from(path / "interactive.csv", "lost")),
                        # Index the sensor ledger using its forward-delivery loss flag.
                        "sensor": Packets(packets_from(path / "sensor/sensor.csv", "lost"))}
        # Open the interval log assembled from the iperf3 receiver measurements.
        with (path / "bulk/bulk.csv").open(newline="") as stream:
            # Read each interval's monotonic endpoint, duration in seconds, and payload byte count.
            self.intervals = [(float(r["mono_ts"]), float(r["interval_s"]), int(r["payload_bytes"]))
                              # Build one interval record per CSV row for later overlap calculations.
                              for r in csv.DictReader(stream)]
        # Collect route snapshots before aligning probes to application paths.
        self.routes = []
        # Locate the route observation saved before periodic sampling.
        first = path / "initial_routes.json"
        # Some runs start without a separate initial route snapshot.
        if first.exists():
            # Include that snapshot as a candidate for early probe assignments.
            self.routes.append(load(first))
        # Append the periodic route observations from the JSON Lines file.
        self.routes.extend(json.loads(line) for line in (path / "routes.jsonl").read_text().splitlines())
        # The controller snapshot time identifies the actual observation of installed assignments.
        # Retain observations with a controller timestamp so they can be aligned with probe sends.
        ordered = sorted((r for r in self.routes if r.get("controller_ts") is not None),
                         # Order snapshots by the instant at which the assignments were observed.
                         key=lambda r: r["controller_ts"])
        # Build the timestamp index for finding the last known route for a probe.
        route_times = [r["controller_ts"] for r in ordered]
        # Collect same-path probe samples for bulk and sensor traffic separately.
        selected = {"bulk": [], "sensor": []}
        # Read each fixed branch's probe log in a reproducible order.
        for file in sorted((path / "probes").glob("probes_P*.csv")):
            # Extract the path identifier, such as P4, from the file name.
            branch = file.stem.split("_")[-1]
            # Read the forward loss indicator from each probe record on that branch.
            for probe in packets_from(file, "forward_lost", branch):
                # Find the latest route observation at or before this probe's send time.
                index = bisect.bisect_right(route_times, probe.sent) - 1
                # A probe sent before the first observation has no confirmed application route.
                if index >= 0:
                    # Check whether either measured class was assigned to this branch.
                    for cls in selected:
                        # Compare the recorded assignment for this class with the probe's fixed path.
                        if ordered[index]["confirmed"].get(cls) == branch:
                            # Keep the sample as a companion measurement for this class.
                            selected[cls].append(probe)
        # Index the matched probes so each analysis window can select its own samples.
        self.companions = {cls: Packets(data) for cls, data in selected.items()}

    # Calculate the service metrics for one class and one interval relative to launch.
    def metrics(self, cls, start_s, stop_s):
        # Translate relative window edges into the monotonic clock used in packet logs.
        a, b = self.origin + start_s, self.origin + stop_s
        # Keep the entire analysis-window duration as the denominator for goodput.
        dt = stop_s - start_s
        # Select application sends for classes that log individual packets.
        data = self.packets[cls].sent_between(a, b) if cls in self.packets else []
        # Select probes matched to this class's confirmed path at send time.
        path_data = self.companions[cls].sent_between(a, b) if cls in self.companions else []
        # Use forward probe loss for TCP bulk and actual application outcomes for UDP classes.
        loss_rows = path_data if cls == "bulk" else data
        # Leave the count and percentage unknown until the outcomes can be established.
        loss = loss_events = None
        # Calculate loss only if the window contains outcomes and every flag is known.
        if loss_rows and all(p.lost is not None for p in loss_rows):
            # Count the observations marked lost in the chosen evidence source.
            loss_events = sum(p.lost for p in loss_rows)
            # Express losses as a percentage of the selected sends.
            loss = 100 * loss_events / len(loss_rows)
        # Use application echoes for interactive RTT and matched probes for the other classes.
        rtt_rows = data if cls == "interactive" else path_data
        # Sort measured RTTs and leave unanswered or unmeasured samples out of the ranks.
        rtts = sorted(p.rtt for p in rtt_rows if p.rtt is not None)
        # Receiver interval coverage is recorded only for the iperf3 bulk stream.
        covered = None
        # Bulk traffic reports received bytes per iperf3 interval.
        if cls == "bulk":
            # Prorate only boundary-crossing iperf3 receiver intervals; keep their coverage.
            # Accumulate the receiver bytes and the duration of observed intervals separately.
            size, covered = 0.0, 0.0
            # Examine each iperf3 receiver interval, including those crossing a window edge.
            for end, duration, count in self.intervals:
                # Intersect the measurement window with the interval ending at this timestamp.
                overlap = max(0.0, min(b, end) - max(a, end - duration))
                # Add the seconds of receiver evidence lying inside the analysis window.
                covered += overlap
                # Attribute a boundary interval's bytes in proportion to the time that overlaps.
                size += count * overlap / duration
            # Convert receiver bytes to megabits per window second when any receiver time is covered.
            goodput = size * 8 / dt / 1e6 if covered else None
        # UDP workloads provide individual payload receipt timestamps.
        else:
            # Include payloads arriving inside this window, even if sent just before it.
            # Convert received payload bytes to application goodput in decimal Mbps.
            goodput = self.packets[cls].bytes_between(a, b) * 8 / dt / 1e6
        # Report goodput, the selected loss percentage, and median RTT.
        return {"goodput_mbps": goodput, "loss_pct": loss, "p50_rtt_ms": percentile(rtts, 0.50),
                # Include tail latency and the number of usable RTT observations behind the percentiles.
                "p95_rtt_ms": percentile(rtts, 0.95), "rtt_samples": len(rtts),
                # Preserve the loss denominator, loss count, and TCP receiver coverage for inspection.
                "loss_samples": len(loss_rows), "loss_events": loss_events, "receiver_coverage_s": covered,
                # Identify the receiver used for interactive echoes and for TCP payload delivery.
                "goodput_source": {"interactive": "echo payload at h1", "bulk": "iperf3 receiver at h5",
                                   # For the sensor stream, report unique payload bytes received at h6.
                                   "sensor": "unique UDP bytes at h6"}[cls],
                # List all paths that contributed same-path probe samples in this window.
                "companion_branches": ",".join(sorted({p.branch for p in path_data})),
                # Label interactive loss as missing echoes and sensor loss as missing forward packets.
                "loss_source": {"interactive": "application echo", "sensor": "forward UDP ledger",
                                # Label bulk loss as a forward probe measurement on the same path.
                                "bulk": "same-path forward probe"}[cls],
                # Identify whether the RTT came from actual interactive echoes or companion probes.
                "rtt_source": "application echo" if cls == "interactive" else "same-path probe"}

    # Choose a scenario's reporting windows in seconds relative to workload launch.
    def windows(self):
        # Steady traffic is evaluated after the initial warm-up.
        if self.case == "steady":
            # Use the saved warm-up when present, defaulting to ten seconds.
            return [("steady", self.manifest.get("warmup_s", 10), self.duration)]
        # An infeasible-policy run introduces an override at ten seconds.
        if self.case == "infeasible":
            # Compare the pre-override baseline with observations starting at eleven seconds.
            return [("baseline", 1, 10), ("override", 11, self.duration)]
        # A local smoke test measures the short end-to-end exercise in one window.
        if self.case == "smoke":
            # Include the entire recorded smoke-test duration.
            return [("smoke", 0, self.duration)]
        # Split dynamic runs into the pre-change baseline, transition, and degraded-link windows.
        return [("baseline", 10, 30), ("transition", 30, 38), ("degraded_link", 38, 60),
                # Start recovery analysis five seconds after the scheduled restoration at sixty seconds.
                ("recovery", 65, self.duration)]


# Combine repeated runs only when they describe comparable measurements.
def aggregate(trials):
    # Keep a separate collection of trial rows for each comparison group.
    groups = defaultdict(list)
    # Define a group by scenario, forwarding mode, time window, and traffic class.
    keys = ("scenario", "mode", "window", "class_id")
    # Read each per-trial service result once.
    for row in trials:
        # Add it to the matching group in the same dimension order.
        groups[tuple(row[k] for k in keys)].append(row)
    # Collect the completed summary rows for CSV export.
    result = []
    # Visit groups in sorted order for repeatable output.
    for key, group in sorted(groups.items()):
        # Restore the dimension names and record how many trial rows belong to this group.
        item = {**dict(zip(keys, key)), "runs": len(group)}
        # Summarize each service metric independently.
        for metric in METRICS:
            # Exclude unavailable values while retaining valid zeros.
            vals = [row[metric] for row in group if row[metric] is not None]
            # Record the sample size actually available for this metric.
            item[metric + "_n"] = len(vals)
            # Calculate the mean of the available trial values.
            item[metric + "_mean"] = statistics.mean(vals) if vals else None
            # Report sample standard deviation only when at least two trial values are available.
            item[metric + "_sd"] = statistics.stdev(vals) if len(vals) > 1 else None
        # Add the group's measured statistics to the output table.
        result.append(item)
    # Return all grouped summaries for CSV files and charts.
    return result


# Draw the delay scenario with the control-plane observation on the workload timeline.
def plot_delay_series(out, rows, checks, marker):
    """Compare one-second service measurements with confirmed controller observations."""
    # Load the plotting interface when this chart is requested.
    from matplotlib import pyplot as plt

    # Show interactive application echo latency in the first panel.
    panels = (("interactive", "p95_rtt_ms", "Interactive echo p95 RTT (ms)"),
              # Show delivered TCP throughput in the second panel.
              ("bulk", "goodput_mbps", "Bulk receiver goodput (Mbps)"),
              # Show sensor forward loss in the third panel.
              ("sensor", "loss_pct", "Sensor forward loss (%)"))
    # Use a solid brown trace for the single-path baseline.
    styles = {"B0": ("Single path", "#ae5519", "-"),
              # Distinguish fixed per-class forwarding with a blue trace.
              "B1": ("Fixed split", "#1d5993", "-"),
              # Distinguish adaptive forwarding with a dashed green trace.
              "B2": ("Adaptive", "#06705f", (0, (4, 2)))}
    # Restrict the comparison to modes present in the delay evidence.
    modes = sorted({row["mode"] for row in rows})
    # Align all three service panels to the same time axis.
    fig, axes = plt.subplots(3, 1, figsize=(11, 7.8), sharex=True)
    # Reserve space above the panels for the explanation and below them for timing evidence.
    fig.subplots_adjust(left=0.095, right=0.98, bottom=0.145, top=0.758, hspace=0.54)
    # Place the scenario title above the measurements.
    fig.text(0.095, 0.956, "Application performance during a core-link delay change",
             # Give the figure title greater visual weight than the panel titles.
             fontsize=19, weight="semibold", color="#172c3a")
    # Explain that each plotted point averages per-run values from one second.
    fig.text(0.095, 0.915, "Each point is the mean of the per-run metric for a one-second interval.",
             # Style the statistical explanation as a subtitle.
             fontsize=10.5, color="#425664")
    # Extend the time axis to the latest recorded interval endpoint.
    duration = max(row["to_s"] for row in rows)
    # Match each traffic class and metric to its own panel.
    for ax, (cls, metric, title) in zip(axes, panels):
        # Label the panel with the measurement source or metric and its units.
        ax.set_title(title, fontsize=11, loc="left", pad=7, weight="semibold", color="#172c3a")
        # Shade the scheduled interval during which the link delay is elevated.
        ax.axvspan(30, 60, color="#edf2f7", zorder=0)
        # Mark both the scheduled delay increase and restoration.
        for t in (30, 60):
            # Use dashed boundaries so scheduled changes are distinct from the observed route change.
            ax.axvline(t, color="#71808b", lw=0.9, ls="--", zorder=1)
        # A measured P4 observation is optional when plotting a subset of modes or trials.
        if marker is not None:
            # Place a dotted line at the representative controller observation time.
            ax.axvline(marker[1], color=styles["B2"][1], lw=1.2, ls=":", zorder=2)
        # Add one measurement trace for each forwarding mode that was tested.
        for mode in modes:
            # Keep only records for the current mode and service class.
            selected = [row for row in rows if row["mode"] == mode and row["class_id"] == cls]
            # Count distinct trials for the legend entry.
            n = len({row["run"] for row in selected})
            # Group values from different trials by the center of their measurement interval.
            bins = defaultdict(list)
            # Visit each eligible one-second record for this mode and class.
            for row in selected:
                # Exclude missing measurements from the mean for that interval.
                if row[metric] is not None:
                    # Store the value at the midpoint between the interval's start and end.
                    bins[(row["from_s"] + row["to_s"]) / 2].append(row[metric])
            # Retrieve the displayed mode name, color, and line pattern.
            name, color, line = styles[mode]
            # Order the interval midpoints from earliest to latest.
            xs = sorted(bins)
            # Plot the cross-run mean at each midpoint using the mode's style.
            ax.plot(xs, [statistics.mean(bins[t]) for t in xs], color=color, ls=line,
                    # Label the trace with its forwarding mode and total number of trials.
                    lw=1.7, label=f"{mode}  {name} (n={n})", zorder=3)
        # Add horizontal guides to support comparisons within the metric scale.
        ax.grid(axis="y", color="#dbe3e8", lw=0.7)
        # Remove the top and right borders from each panel.
        ax.spines[["top", "right"]].set_visible(False)
        # Style the remaining borders consistently across service panels.
        for spine in ("left", "bottom"):
            # Use subdued axis lines to keep the data traces distinct.
            ax.spines[spine].set_color("#a6b1b9")
        # Keep tick marks readable without obscuring the measurements.
        ax.tick_params(length=3, colors="#435762", labelsize=9)
    # Show elapsed seconds since workload launch along the shared bottom axis.
    axes[-1].set(xlim=(0, duration), xlabel="Time since workload launch (s)")
    # Build one shared legend from the mode traces in the first panel.
    fig.legend(*axes[0].get_legend_handles_labels(), loc="upper left", ncol=3,
               # Place the legend between the figure description and the measurements.
               bbox_to_anchor=(0.089, 0.885), frameon=False, fontsize=10)
    # Attach event labels to the interactive panel at the top.
    ax = axes[0]
    # The shaded interval uses the schedule. The dotted line uses one observed controller poll.
    # Position the delay-increase label at the scheduled thirty-second mark.
    for t, label, align in ((30, "30 s   Delay raised", "right"),
                            # Position the restoration label at sixty seconds with its text extending to the right.
                            (60, "60 s   Delay restored", "left")):
        # Anchor the label by elapsed time horizontally and by panel height vertically.
        ax.text(t, 1.215, label, transform=ax.get_xaxis_transform(),
                # Use each event's chosen alignment so the annotations stay clear of each other.
                ha=align, va="bottom", fontsize=9, color="#435762")
    # Add a measured migration label only when a P4 observation exists.
    if marker is not None:
        # Retrieve the trial identifier and the poll time relative to workload launch.
        run_id, observed_at = marker
        # Label that observation with its trial and timestamp to avoid implying a cross-run mean.
        ax.text(observed_at, 1.04, f"B2 confirmed on P4 · {run_id} · {observed_at:.2f} s",
                # Keep the label height fixed and use the same color as the adaptive trace.
                transform=ax.get_xaxis_transform(), fontsize=9, color=styles["B2"][1])
    # Collect elapsed times from link readback to first observed interactive use of P4.
    waits = [row["first_observed_P4_after_injection_s"] for row in checks
             # Exclude runs without an observed switch to P4 from the timing range.
             if row.get("first_observed_P4_after_injection_s") is not None]
    # Display a wait-time note only when at least one measurement is available.
    if waits:
        # Format the measured range across trials or the single available measurement.
        elapsed = f"{min(waits):.2f}–{max(waits):.2f}" if len(waits) > 1 else f"{waits[0]:.2f}"
        # Place the timing note beneath the shared time axis.
        fig.text(0.095, 0.041,
                 # Specify that the endpoint is the first controller poll showing the interactive route on P4.
                 f"The first controller poll showing B2 interactive on P4 occurred {elapsed} s "
                 # Name the link readback as the starting point and show the contributing trial count.
                 f"after link-change readback (n={len(waits)}).", fontsize=10, color=styles["B2"][1])
    # Save the delay chart with a white background at presentation resolution.
    fig.savefig(out / "time_series_delay.png", dpi=200, facecolor="white")
    # Release the delay figure before building the other comparisons.
    plt.close(fig)


# Convert one measured switch delay to elapsed time since workload launch.
def representative_p4(checks):
    """Locate one measured P4 observation on the same time axis as the workload."""
    # Examine the supplied run checks in their existing order.
    for row in checks:
        # Retrieve the interval from link-change readback to the first confirmed P4 poll.
        wait = row.get("first_observed_P4_after_injection_s")
        # Use the first run with an observed interval, including a possible zero-second wait.
        if wait is not None:
            # Locate the raw event and manifest files for that specific run.
            run = Path(row["run"])
            # Read the first scheduled link-change event from the event log.
            event = json.loads((run / "events.jsonl").read_text().splitlines()[0])
            # Express its measured readback timestamp relative to the workload launch clock.
            readback = event["evidence"]["mono_ts"] - load(run / "manifest.json")["start_mono_s"]
            # Add the observed wait and return the run label with its P4 observation time.
            return run.name, readback + wait
    # Omit the chart marker when no run has a recorded P4 observation.
    return None


# Produce scenario time series and multi-mode comparisons from measured results.
def plots(out, timeline, summary, checks=()):
    # Load the plotting library only when PNG output is requested.
    import matplotlib
    # Select a noninteractive backend suitable for an SSH session on the VM.
    matplotlib.use("Agg")
    # Import the plotting interface after selecting the backend.
    from matplotlib import pyplot as plt

    # Use p95 RTT to represent the interactive service.
    panels = (("interactive", "p95_rtt_ms", "Interactive p95 RTT (ms)"),
              # Use delivered goodput to represent the bulk transfer.
              ("bulk", "goodput_mbps", "Bulk goodput (Mbps)"),
              # Use forward loss to represent the sensor stream.
              ("sensor", "loss_pct", "Sensor forward loss (%)"))
    # Assign consistent colors to all modes, including the local smoke test.
    colors = {"B0": "#8a523b", "B1": "#256477", "B2": "#236647", "LOCAL": "#475569"}
    # Process every scenario present in the per-second timeline.
    for case in sorted({r["scenario"] for r in timeline}):
        # Gather this scenario's rows across traffic classes, modes, and repeats.
        rows = [r for r in timeline if r["scenario"] == case]
        # Enumerate the modes available for this specific scenario.
        modes = sorted({r["mode"] for r in rows})
        # The delay chart also needs timing evidence for the adaptive path change.
        if case == "delay":
            # Select the adaptive delay checks used to annotate that event.
            delay_checks = [r for r in checks if r["scenario"] == "delay" and r["mode"] == "B2"]
            # Draw the delay-specific panels and their representative observed P4 marker.
            plot_delay_series(out, rows, delay_checks, representative_p4(delay_checks))
        # Use the common time-series layout for the other scenarios.
        else:
            # Share time across the service panels and let the layout size their labels.
            fig, axes = plt.subplots(3, 1, figsize=(9, 7), sharex=True, layout="constrained")
            # Select the class, metric, and units to display in each panel.
            for ax, (cls, metric, ylabel) in zip(axes, panels):
                # Build a separate trace for each observed forwarding mode.
                for mode in modes:
                    # Collect trial values at each elapsed second for the current trace.
                    bins = defaultdict(list)
                    # Inspect this scenario's one-second measurements.
                    for row in rows:
                        # Keep rows with the selected mode and class and a defined metric value.
                        if row["mode"] == mode and row["class_id"] == cls and row[metric] is not None:
                            # Group observations by the start of the one-second interval.
                            bins[row["from_s"]].append(row[metric])
                    # Sort time bins so the trace follows the experiment timeline.
                    xs = sorted(bins)
                    # Draw the trace only when at least one measured value is present.
                    if xs:
                        # Display the mean of the available runs at each interval start.
                        ax.plot(xs, [statistics.mean(bins[x]) for x in xs], label=mode, color=colors[mode])
                # Mark link events for the bandwidth and loss scenarios.
                if case in ("bandwidth", "loss"):
                    # Use the scheduled times for the injected change and its reversal.
                    for x in (30, 60):
                        # Distinguish event times from performance traces with dashed vertical lines.
                        ax.axvline(x, linestyle="--", linewidth=0.9, color="#77818b")
                # Put the metric name and units next to its axis.
                ax.set_ylabel(ylabel)
                # Add a light grid to help read values across the panel.
                ax.grid(alpha=0.2)
            # Place the mode legend on the top panel of the shared figure.
            axes[0].legend()
            # Label the time origin as the start of the workloads.
            axes[-1].set_xlabel("Seconds since workload launch")
            # Name the scenario at the top of the figure.
            fig.suptitle(f"{case.capitalize()} scenario")
            # Save a separate time-series PNG for this scenario.
            fig.savefig(out / f"time_series_{case}.png", dpi=160)
            # Release the figure before producing any comparison bars.
            plt.close(fig)
        # Compare modes during steady operation or the fully degraded link window.
        window = "steady" if case == "steady" else "degraded_link"
        # Select the summary rows for this scenario and comparison window.
        candidates = [r for r in summary if r["scenario"] == case and r["window"] == window]
        # A mode comparison requires multiple modes and a matching summary window.
        if len(modes) < 2 or not candidates:
            # Skip the bar chart when those requirements are not met.
            continue
        # Allocate side-by-side panels for the three service metrics.
        fig, axes = plt.subplots(1, 3, figsize=(10, 3.7), layout="constrained")
        # Match each class to its comparison metric and axis.
        for ax, (cls, metric, ylabel) in zip(axes, panels):
            # Keep only modes with a defined across-run mean for this class.
            st = [r for r in candidates if r["class_id"] == cls and r[metric + "_mean"] is not None]
            # Assign consecutive bar positions to the available modes.
            for ix, item in enumerate(st):
                # Retrieve the trial mean and its sample standard deviation.
                mean, sd = item[metric + "_mean"], item[metric + "_sd"]
                # Draw the mean in the forwarding mode's assigned color.
                ax.bar(ix, mean, color=colors[item["mode"]])
                # Show variability only when the summary includes a sample standard deviation.
                if sd is not None:
                    # Center error bars at the mean and extend them by one sample standard deviation.
                    ax.errorbar(ix, mean, yerr=sd, color="#263238", capsize=4)
            # Label each bar with its mode and number of available metric values.
            ax.set_xticks(range(len(st)), [f"{r['mode']}\nn={r[metric + '_n']}" for r in st])
            # Identify the metric and its units for this class's comparison.
            ax.set_ylabel(ylabel)
        # Name both the scenario and the time window represented by the bars.
        fig.suptitle(f"{case.capitalize()} / {window.replace('_', ' ')}")
        # Write the multi-mode comparison to a scenario-specific PNG.
        fig.savefig(out / f"compare_{case}.png", dpi=160)
        # Release the completed comparison figure.
        plt.close(fig)


# Report changes in the emulated link queues' drop counters during a steady trial.
def display_queue_drops(path, warmup):
    # Identify snapshots before traffic, at warm-up end, and after measurement.
    labels = ("before", f"t{warmup:g}", "after")
    # Build the expected queue-discipline snapshot paths for this run.
    paths = [path / f"qdiscs-{label}.json" for label in labels]
    # Require all three snapshots before comparing the two intervals.
    if not all(p.is_file() for p in paths):
        # Leave the optional diagnostic out when its evidence is incomplete.
        return
    # Collect per-queue counters in the order the snapshots were taken.
    readings = []
    # Read each saved snapshot in chronological order.
    for file in paths:
        # Decode the captured queue-discipline statistics.
        snapshot = load(file)
        # A parent qdisc may also count its child's drops. Compare only netem leaves.
        # Associate each cumulative drop count with its device and queue handle.
        counts = {(q["dev"], q["handle"]): q["drops"] for q in snapshot.get("qdiscs", [])
                  # Keep netem queues that actually reported a drop counter.
                  if q.get("kind") == "netem" and "drops" in q}
        # Detect snapshots without usable per-queue measurements.
        if not counts:
            # Identify which snapshot lacks drop statistics.
            print(f"Netem drop counters unavailable in {file.name}: "
                  # Show the collection error when one was recorded, otherwise explain the missing counters.
                  + snapshot.get("error", "no netem leaf with drop statistics"))
            # Stop the diagnostic because an interval would lack a comparable endpoint.
            return
        # Preserve the complete counter mapping for comparison with its neighbor.
        readings.append(counts)
    # Pair consecutive snapshots to separate warm-up drops from later drops.
    for i, (a, b) in enumerate(zip(readings, readings[1:])):
        # Detect changed queue identities or decreases that indicate a counter reset.
        if a.keys() != b.keys() or any(b[k] < a[k] for k in a):
            # Name the interval whose snapshots cannot be subtracted reliably.
            print(f"Netem queues changed or counters reset between {labels[i]} and {labels[i + 1]}.")
            # Skip that interval and still check the next pair of snapshots.
            continue
        # Format positive counter increases by device in a stable order.
        deltas = [f"{dev} +{b[dev, handle] - a[dev, handle]}" for dev, handle in sorted(b)
                  # Leave queues with unchanged counters out of the displayed list.
                  if b[dev, handle] > a[dev, handle]]
        # Print the interval and increases, or an explicit zero when no counts rose.
        print(f"Switch netem drops {labels[i]} -> {labels[i + 1]}: " + (", ".join(deltas) or "0"))


# Display the measured service targets and supporting diagnostics for steady traffic.
def display_steady(run, trials, check):
    """Print the three graded application metrics together with their measured routes."""
    # Read the host-pair connectivity counts from the run manifest.
    pings = run.manifest["pingall"]
    # Get the steady measurement window shared by these three class rows.
    start, end = trials[0]["from_s"], trials[0]["to_s"]
    # Print the beginning and end of the measured interval in seconds.
    print(f"Steady window {start:g}-{end:g} s. "
          # Show successful host-pair checks out of the number attempted.
          f"Ping {pings['sent'] - pings['failed']}/{pings['sent']}.")
    # Index the run's saved policy thresholds by traffic class.
    policies = {c["class_id"]: c for c in load(run.path / "policies.json")["classes"]}
    # Pair interactive p95 latency with its configured upper bound.
    metrics = {"interactive": ("p95_rtt_ms", "echo p95 RTT", "ms", "<=", "max_p95_rtt_ms"),
               # Pair h5 receive goodput with the bulk class's minimum throughput.
               "bulk": ("goodput_mbps", "h5 receiver goodput", "Mbps", ">=", "min_goodput_mbps"),
               # Pair forward packet loss with the sensor class's maximum loss percentage.
               "sensor": ("loss_pct", "forward UDP loss", "%", "<=", "max_loss_pct")}
    # Display the measured result for each class in this run.
    for row in trials:
        # Select the class identified in the trial row.
        cls = row["class_id"]
        # Look up the report field, description, units, comparison sign, and policy key.
        key, label, unit, sign, target = metrics[cls]
        # Distinguish an unavailable measurement from a measured numeric value.
        value = "unavailable" if row[key] is None else f"{row[key]:.3f}"
        # List confirmed branches observed during measurement, if any were recorded.
        branches = "/".join(check["confirmed_during_measurement"][cls]) or "unobserved"
        # Start without an optional packet-count detail.
        extra = ""
        # Add the actual loss count for sensor traffic when its outcome is known.
        if cls == "sensor" and row["loss_events"] is not None:
            # Show how many of the sensor sends were counted as lost.
            extra = f", {row['loss_events']}/{row['loss_samples']} lost"
        # Display the measured result alongside the threshold saved with that trial.
        print(f"{cls} ({branches}): {label} {value} {unit} (target {sign} {policies[cls][target]:g} {unit}){extra}")
    # Inspect the pacing of both senders that logged individual UDP packets.
    for cls in ("interactive", "sensor"):
        # Select the sends that fall inside the steady measurement interval.
        packets = run.packets[cls].sent_between(run.origin + start, run.origin + end)
        # Include both window edges so a pause that crosses a boundary remains visible.
        # Surround the observed send times with the exact beginning and end of the window.
        times = [run.origin + start, *(packet.sent for packet in packets), run.origin + end]
        # Convert the longest interval between adjacent timestamps to milliseconds.
        gap_ms = 1000 * max(b - a for a, b in zip(times, times[1:]))
        # Report the average UDP sending rate over the full window.
        print(f"{cls} UDP sender: {len(packets) / (end - start):.1f} packets/s, "
              # Include the longest observed pause so a bursty sender is visible.
              f"longest gap in the measurement window {gap_ms:.1f} ms.")
    # Locate the iperf3 client's own whole-session report.
    client_report = run.path / "bulk/client.json"
    # Print TCP diagnostics only when the client JSON is available.
    if client_report.is_file():
        # Read the end-of-test statistics, allowing for an incomplete report.
        end = load(client_report).get("end", {})
        # Extract CPU use on the sending host as measured by iperf3.
        cpu = end.get("cpu_utilization_percent", {}).get("host_total")
        # Retrieve the sender's TCP retransmission count for the full transfer.
        retransmits = end.get("sum_sent", {}).get("retransmits")
        # Require both diagnostics before printing the combined status line.
        if cpu is not None and retransmits is not None:
            # Display sender CPU as a percentage of one core for the entire iperf3 session.
            print(f"Whole iperf3 session: sender CPU {cpu:.1f}% of one core, "
                  # Report the session retransmission count alongside CPU use.
                  f"TCP retransmissions {retransmits}.")
    # Compare netem drops across the start of the steady measurement window.
    display_queue_drops(run.path, trials[0]["from_s"])


# Coordinate run discovery, metric calculation, acceptance checks, and report export.
def main():
    # Reuse the module's description in the command-line help.
    parser = argparse.ArgumentParser(description=__doc__)
    # Accept multiple inputs so one analysis can cover several sets of runs.
    parser.add_argument("inputs", nargs="+", type=Path, help="Run directories or parents of repeated runs.")
    # Require a destination directory for the new reports.
    parser.add_argument("--out", required=True, type=Path)
    # Allow tabular reports to be produced without loading the plotting library.
    parser.add_argument("--no-plots", action="store_true")
    # Parse the requested inputs and reporting options.
    args = parser.parse_args()
    # Recursively find manifests, deduplicate overlapping inputs, and use stable ordering.
    paths = sorted({p.resolve() for folder in args.inputs for p in folder.rglob("manifest.json")})
    # Track manifests that never reached the collected state.
    missing = [p for p in paths if load(p).get("state") != "collected"]
    # Keep only completed collections for metric calculations.
    paths = [p for p in paths if p not in missing]
    # Detect inputs that contain no usable trial.
    if not paths:
        # Report the input error through the command-line parser.
        parser.error("No collected run manifests were found.")
    # Keep separate collections for per-window metrics, per-second metrics, and check results.
    trials, timeline, checks = [], [], []
    # Use the project module that evaluates each scenario's acceptance criteria.
    from experiment_checks import evaluate
    # Process the collected trials one at a time.
    for path in paths:
        # Load the measurements stored alongside this manifest.
        run = Run(path.parent)
        # Carry the run path, scenario, and forwarding mode into all derived rows.
        common = {"run": str(run.path), "scenario": run.case, "mode": run.mode}
        # Gather this single run's named-window measurements for the acceptance checks.
        trial = []
        # Use the windows defined for this particular scenario.
        for name, a, b in run.windows():
            # Measure all three traffic classes in each named window.
            for cls in CLASSES:
                # Record the run identity, class, and bounds for this per-trial result.
                trial.append({**common, "window": name, "from_s": a, "to_s": b, "class_id": cls,
                              # Add the metric values and their evidence sources to the same row.
                              **run.metrics(cls, a, b)})
        # Append this completed run's rows to the cross-run measurement table.
        trials.extend(trial)
        # Apply the scenario criteria and retain the run identity with their verdict.
        check = {**common, **evaluate(run, trial)}
        # Keep every run's check results for the JSON report and chart annotations.
        checks.append(check)
        # The steady scenario has a dedicated per-class console summary.
        if run.case == "steady":
            # Show connectivity, class targets, measured paths, and pacing diagnostics.
            display_steady(run, trial, check)
        # Inspect individual acceptance gates when the check result contains them.
        if check.get("gates"):
            # Collect the names of conditions that did not pass.
            failed = [k for k, passed in check["gates"].items() if not passed]
            # Add a diagnostic line only when at least one gate needs attention.
            if failed:
                # Print the gate names so the corresponding measurements can be inspected.
                print("Checks needing review: " + ", ".join(failed))
        # Print the scenario verdict with its forwarding mode.
        print(f"{check['mode']} {check['scenario']}: {check['verdict']}")
        # Start one time bin per second through the recorded duration.
        for a in range(math.ceil(run.duration)):
            # Clip the final bin to the duration if the run ends partway through a second.
            b = min(a + 1, run.duration)
            # Calculate the same per-second metrics separately for each class.
            for cls in CLASSES:
                # Store both the bin boundaries and the measurements for plotting or later inspection.
                timeline.append({**common, "from_s": a, "to_s": b, "class_id": cls, **run.metrics(cls, a, b)})
    # Create the requested output directory, including any missing parents.
    args.out.mkdir(parents=True, exist_ok=True)
    # Calculate comparable across-run statistics from the named-window results.
    summary = aggregate(trials)
    # Export individual trial rows so every summary can be traced to its input.
    write_csv(args.out / "trial_metrics.csv", trials)
    # Write the per-second values used to generate the scenario time series.
    write_csv(args.out / "time_series.csv", timeline)
    # Save sample sizes, means, and sample standard deviations for all groups.
    write_csv(args.out / "summary_metrics.csv", summary)
    # Select just the steady scenario for its dedicated comparison table.
    steady = [row for row in summary if row["scenario"] == "steady"]
    # Only produce that table when steady measurements were supplied.
    if steady:
        # Write steady-state summaries separately for convenient baseline comparisons.
        write_csv(args.out / "summary_steady.csv", steady)
    # Store the per-run verdicts and the directories of incomplete collections together.
    (args.out / "checks.json").write_text(json.dumps({"runs": checks, "uncollected": [str(p.parent) for p in missing]},
                                                    # Pretty-print strict JSON, rejecting nonfinite numbers, and end
                                                    # the file with a newline.
                                                    indent=2, allow_nan=False) + "\n")
    # Skip chart generation when the caller requests tables alone.
    if not args.no_plots:
        # Draw the available scenario charts using the collected data and check results.
        plots(args.out, timeline, summary, checks)
    # Tell the operator where to find the finished analysis.
    print(f"Analysis: {args.out.resolve()}")
    # Signal success only when every manifest was collected and every run has a passing verdict.
    return 0 if not missing and all(c["verdict"] in ("PASS", "LOCAL WORKLOADS PASS") for c in checks) else 1


# Run the command-line analysis only when the file is executed as a script.
if __name__ == "__main__":
    # Handle the expected errors raised while loading or interpreting evidence.
    try:
        # Return the overall analysis verdict to the calling shell or experiment runner.
        sys.exit(main())
    # Catch filesystem errors, invalid values, and missing evidence keys.
    except (OSError, ValueError, KeyError) as error:
        # Exit with a concise diagnostic that includes the underlying failure.
        sys.exit(f"Analysis failed: {error}")
