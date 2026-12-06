"""Extract control-plane timing and switch evidence from integrated experiment runs."""

import argparse
import ast
import csv
import hashlib
import json
import re
import zipfile
from pathlib import Path


def read_json(path, default=None):
    return json.loads(path.read_text(encoding="utf-8")) if path.is_file() else default


def lines(path):
    if not path.is_file():
        return []
    with path.open(encoding="utf-8") as source:
        return [json.loads(line) for line in source if line.strip()]


def write_csv(path, rows, fields):
    with path.open("w", encoding="utf-8", newline="") as out:
        writer = csv.DictWriter(out, fieldnames=fields)
        writer.writeheader()
        writer.writerows(rows)


LOG_EVENT = re.compile(r"class=(\w+) from=(\w+) to=(\w+) phase=(\w+) mono_ts=([\d.]+) details=(\{.*\})")


def transactions(folder):
    """The normal controller log retains transactions even when its snapshot rolls over."""
    results = []
    current = None
    log = folder / "controller.log"
    if not log.is_file():
        return results
    for line in log.read_text(encoding="utf-8", errors="replace").splitlines():
        match = LOG_EVENT.search(line)
        if not match:
            continue
        cid, old, new, phase, timestamp, details = match.groups()
        if phase == "requested":
            current = dict(class_id=cid, old=old, new=new, requested=float(timestamp), events=[])
            results.append(current)
        if current is not None and (cid, old, new) == (current["class_id"], current["old"], current["new"]):
            current["events"].append(dict(phase=phase, ts=float(timestamp), **ast.literal_eval(details)))
    return results


def event_time(transaction, phase, step=None):
    return next((event["ts"] for event in (transaction or {}).get("events", [])
                 if event["phase"] == phase and (step is None or event.get("step") == step)), None)


def interval_ms(start, end):
    return round((end - start) * 1000, 3) if None not in (start, end) and start <= end else None


def convergence(folder, run, meta, policies, network):
    events = lines(folder / "events.jsonl")
    decisions = lines(folder / "route_decisions.jsonl")
    snapshots = lines(folder / "routes.jsonl")
    windows = lines(folder / "probes/windows.jsonl")
    receipts = {(p["branch_id"], p["mono_ts"]) for p in lines(folder / "probes/posts.jsonl")
                if p.get("accepted") is True and p.get("status") == 200}
    txs = transactions(folder)
    branches = {tuple(p["nodes"]): branch for branch, p in policies["probe_branches"].items()}
    classes = {c["class_id"]: c for c in policies["classes"]}
    links = {link["link_id"]: link for link in network["core_links"]}
    rows = []
    for i, change in enumerate(events):
        cmd, evidence = change["input"], change["evidence"]
        if cmd.get("link_id") not in links:
            continue
        link = links[cmd["link_id"]]
        branch = link["branch"]
        key = next(key for key in ("delay_ms", "loss_pct", "bw_mbps") if key in cmd)
        cid, metric, limit_key = {
            "delay_ms": ("interactive", "p95_rtt_ms", "max_p95_rtt_ms"),
            "loss_pct": ("sensor", "loss_pct", "max_loss_pct"),
            "bw_mbps": ("bulk", None, None),
        }[key]
        limit = classes[cid][limit_key] if limit_key else None
        recovers = cmd[key] == link[key]
        applied = evidence["mono_ts"]
        t0 = meta["start_mono_s"]
        started = t0 + change["started_s"]
        until = (t0 + events[i + 1]["started_s"] if i + 1 < len(events) else t0 + meta["duration_s"])
        accepted = [w for w in windows if w["branch_id"] == branch and (branch, w["mono_ts"]) in receipts
                    and metric and w.get(metric) is not None]
        before = [w for w in accepted if w["mono_ts"] < started]
        sample = next((w for w in accepted if applied <= w["mono_ts"] < until
                       and ((w[metric] <= limit) if recovers else (w[metric] > limit))), None)
        before_state = [s for s in snapshots if s.get("controller_ts") is not None
                        and 0 < started - s["controller_ts"] <= 2.5]
        seen_before = before_state[-1]["confirmed"].get(cid) if before_state else None
        changed = []
        for d in decisions:
            if d.get("class_id") != cid or not applied <= d["mono_ts"] < until:
                continue
            old, new = branches.get(tuple(d.get("old_path") or ())), branches.get(tuple(d.get("new_path") or ()))
            if old and new and old != new and ((new == branch) if recovers else (old == branch)):
                changed.append((d, old, new))
        decision, old, new = changed[0] if changed else ({}, None, None)
        dt = decision.get("mono_ts")
        next_decision = min((d["mono_ts"] for d in decisions if dt is not None and d["mono_ts"] > dt
                             and d.get("class_id") == cid and d.get("old_path") != d.get("new_path")), default=until)
        tx = next((v for v in txs if dt is not None and v["class_id"] == cid and v["old"] == old
                   and v["new"] == new and dt - 0.000001 <= v["requested"] < min(until, next_decision)), None)
        completed = event_time(tx, "complete")
        # Recovery attempts can produce more barrier confirmations. Never count
        # the rollback's ingress acknowledgements as a successful new path.
        ingress = event_time(tx, "barrier_confirmed", "switch_ingress") if completed is not None else None
        stage = event_time(tx, "barrier_confirmed", "stage") if completed is not None else None
        sample_ts = sample["mono_ts"] if sample else None
        prior = before[-1] if before and started - before[-1]["mono_ts"] <= 2.5 else {}
        eligible = bool(prior) and ((prior[metric] > limit) if recovers else (prior[metric] <= limit))
        observed_metric = (decision.get("observed_metrics") or {}).get(metric)
        target_metric = (decision.get("backup_metrics") or {}).get(metric)
        compliant_decision = not recovers and observed_metric is not None and observed_metric <= limit
        if seen_before is None:
            context = "prior forwarding sample unavailable"
        elif (seen_before == branch) == recovers:
            context = "already on restored branch" if recovers else "already off changed branch"
        elif metric is None:
            context = "capacity supplied by tc readback"
        elif not prior:
            context = "fresh prior probe unavailable"
        elif not eligible:
            context = "already within limit before recovery" if recovers else "already violated before degradation"
        elif sample_ts is None:
            context = "no acknowledged threshold observation in window"
        elif dt is not None and sample_ts > dt:
            context = "decision precedes selected probe window"
        elif dt is None:
            context = "probe changed; no matching route decision"
        elif compliant_decision or "elective" in decision.get("reason", "").lower():
            context = "route changed; decision does not establish threshold response"
        elif completed is None:
            context = "probe and decision observed; new route unconfirmed"
        elif ingress is None or ingress >= until:
            context = "ingress confirmation outside the observation window"
        else:
            context = "ordered probe, decision and confirmed route"
        probe_transition = context in ("probe changed; no matching route decision",
                                       "probe and decision observed; new route unconfirmed",
                                       "ordered probe, decision and confirmed route")
        ordered = context == "ordered probe, decision and confirmed route"
        end_state = [s for s in snapshots if s.get("controller_ts") is not None
                     and applied <= s["controller_ts"] < until]
        rows.append(dict(run=run, mode=meta["mode"], event="restore" if recovers else "degrade",
                         link=cmd["link_id"], setting=key, value=cmd[key], class_id=cid, affected_branch=branch,
                         prior_branch=seen_before, last_window_branch=end_state[-1]["confirmed"].get(cid) if end_state else None,
                         change_started_mono_s=started, readback_mono_s=applied, notify_http200_by_mono_s=t0 + change["completed_s"],
                         probe_metric=metric, class_limit=limit,
                         previous_accepted_probe_mono_s=prior.get("mono_ts"),
                         previous_accepted_probe_value=prior.get(metric),
                         probe_window_mono_s=sample_ts, probe_value=sample[metric] if sample else None,
                         decision_mono_s=dt, decision_event=decision.get("event"), decision_reason=decision.get("reason"),
                         decision_old_path_metric=observed_metric, decision_target_metric=target_metric,
                         old_branch=old, new_branch=new,
                         requested_mono_s=(tx or {}).get("requested"), stage_barrier_mono_s=stage,
                         ingress_barrier_mono_s=ingress, cleanup_complete_mono_s=completed,
                         sequence_evidence=context, readback_to_probe_ms=interval_ms(applied, sample_ts) if probe_transition else None,
                         probe_to_decision_ms=interval_ms(sample_ts, dt) if probe_transition else None,
                         decision_to_ingress_ms=interval_ms(dt, ingress),
                         readback_to_ingress_ms=interval_ms(applied, ingress) if ordered else None,
                         readback_to_complete_ms=interval_ms(applied, completed) if ordered and completed < until else None,
                         result=("forwarding confirmed" if completed is not None else
                                 "transaction failed" if event_time(tx, "failed") is not None else
                                 "decision without terminal evidence" if dt is not None else "no matching decision")))
    return rows


def checkpoints(folder):
    def order(label):
        if label == "before":
            return -1
        if label == "after":
            return float("inf")
        return float(label.removeprefix("t"))
    return sorted((p.stem.removeprefix("flows-") for p in folder.glob("flows-*.txt")), key=order)


def flow_evidence(folder, run, labels, policies):
    cookies = {int(c["cookie"], 0): c["class_id"] for c in policies["classes"]}
    cookies.update({int(p["cookie"], 0): "probe-" + b for b, p in policies["probe_branches"].items()})
    rows = []
    for label in labels:
        filename = f"flows-{label}.txt"
        switch = None
        for line in (folder / filename).read_text(encoding="utf-8").splitlines():
            if line.startswith("=== "):
                switch = line.split()[1]
            if switch not in {"s2", "s3", "s4", "s5"} or "cookie=" not in line:
                continue
            fields = dict(re.findall(r"(\w+)=([^,\s]+)", line))
            cookie = int(fields["cookie"], 0)
            if cookie not in cookies:
                continue
            rows.append(dict(run=run, checkpoint=label, switch=switch, traffic=cookies[cookie],
                             cookie=hex(cookie), src=fields.get("nw_src"), dst=fields.get("nw_dst"),
                             service_field="tp_dst" if "tp_dst" in fields else "tp_src",
                             service_port=fields.get("tp_dst", fields.get("tp_src")), in_port=fields.get("in_port"),
                             action=fields.get("actions"), packets=int(fields["n_packets"]), bytes=int(fields["n_bytes"]),
                             duration_s=fields["duration"].rstrip("s"), source=filename))
    return rows


def port_evidence(folder, run, labels):
    samples = lines(folder / "controller-port-samples.jsonl")
    dumps = {}
    for capture in lines(folder / "controller-ovs-ports.jsonl"):
        for p, rx, rb, tx, tb in re.findall(
                r"(?m)^\s*port\s+(\d+):\s*rx pkts=(\d+),?\s*bytes=(\d+)[^\n]*\n"
                r"\s*tx pkts=(\d+),?\s*bytes=(\d+)", capture.get("dump", "")):
            dumps[capture["checkpoint"], capture["switch"], int(p)] = (
                capture["started_mono_ts"], capture["completed_mono_ts"], int(rx), int(rb), int(tx), int(tb))
    rows = []
    for index, label in enumerate(labels):
        mark = read_json(folder / f"qdiscs-{label}.json", {}).get("mono_ts")
        if mark is None:
            continue
        # Choose the last complete port observation before the runner's readback.
        # Each port in a snapshot can have its own age or a reset interval.
        ports = {}
        for snapshot in samples:
            for p in snapshot["ports"]:
                stamp = p["mono_ts"]
                if 0 <= mark - stamp <= 2.5:
                    key = (p["dpid"], p["port"])
                    if key not in ports or stamp > ports[key]["mono_ts"]:
                        ports[key] = p
        for dpid in range(2, 6):
            for port in (1, 2):
                p = ports.get((dpid, port), {})
                row = dict(run=run, checkpoint=label, switch=f"s{dpid}", port=port,
                           checkpoint_mono_s=mark, sample_mono_s=p.get("mono_ts"))
                row.update({k: p.get(k) for k in ("interval_s", "rx_packets", "tx_packets", "rx_bytes", "tx_bytes",
                                                   "delta_rx_packets", "delta_tx_packets",
                                                   "delta_rx_bytes", "delta_tx_bytes", "rx_mbps", "tx_mbps")})
                current = dumps.get((label, row["switch"], port))
                prev_label = labels[index - 1] if index else None
                previous = dumps.get((prev_label, row["switch"], port))
                row.update(ovs_started_mono_s=current[0] if current else None,
                           ovs_finished_mono_s=current[1] if current else None,
                           previous_ovs_checkpoint=prev_label if previous else None)
                # Separate direct OVS read intervals from the controller's most
                # recent one-second deltas. Counter resets invalidate a subtraction.
                valid = current and previous and all(b >= a for a, b in zip(previous[2:], current[2:]))
                for k, field in enumerate(("rx_packets", "rx_bytes", "tx_packets", "tx_bytes"), 2):
                    row["ovs_" + field] = current[k] if current else None
                    row["ovs_delta_" + field] = current[k] - previous[k] if valid else None
                rows.append(row)
    return rows


def source_hashes(folder):
    files = ["manifest.json", "policies.json", "scenarios.json", "team_sources.json", "events.jsonl",
             "analysis/checks.json", "analysis/trial_metrics.csv", "pingall.txt", "s1_setup_topology.json",
             "link_control.log", "route_decisions.jsonl", "routes.jsonl", "controller.log",
             "probes/windows.jsonl", "probes/posts.jsonl", "controller-port-samples.jsonl", "controller-ovs-ports.jsonl"]
    files += [p.name for pattern in ("flows-*.txt", "qdiscs-*.json") for p in sorted(folder.glob(pattern))]
    return {name: hashlib.sha256((folder / name).read_bytes()).hexdigest() for name in files if (folder / name).is_file()}


def transaction_summary(tx):
    terminal = tx["events"][-1]
    return dict(class_id=tx["class_id"], old_branch=None if tx["old"] == "None" else tx["old"],
                new_branch=tx["new"], requested_mono_s=tx["requested"],
                terminal=terminal["phase"] if terminal["phase"] in ("failed", "complete") else None,
                terminal_mono_s=terminal["ts"] if terminal["phase"] in ("failed", "complete") else None,
                confirmed_branch=terminal.get("confirmed_branch"), stages=[
                    dict(phase=e["phase"], step=e.get("step"), mono_s=e["ts"],
                         **({"flowmods": e["count"]} if "count" in e else {}))
                    for e in tx["events"] if e["phase"] in ("rule_install_sent", "barrier_confirmed", "drain", "error")])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("raw_root", type=Path)
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--archive", action="store_true",
                        help="Save only the indexed raw inputs in selected-inputs.zip.")
    args = parser.parse_args()
    root = args.raw_root.resolve()
    manifests = sorted(root.glob("**/manifest.json"))
    convergence_rows, flow_rows, port_rows, runs = [], [], [], []
    source_folders = {}
    for path in manifests:
        folder = path.parent
        meta = read_json(path)
        if meta.get("state") not in ("collected", "failed") or meta.get("mode") not in ("B0", "B1", "B2"):
            continue
        name = str(folder.relative_to(root)).replace("\\", "/")
        name = folder.name if name == "." else name
        source_folders[name] = folder
        source = source_hashes(folder)
        summary = dict(run=name, mode=meta["mode"], scenario=meta["scenario"], state=meta["state"],
                       duration_s=meta.get("duration_s"), error=meta.get("error"), source_sha256=source)
        runs.append(summary)
        if meta["state"] != "collected":
            continue
        policies, network = read_json(folder / "policies.json"), read_json(folder / "scenarios.json")
        if not policies or not network:
            raise ValueError(f"{folder}: missing per-trial policies.json or scenarios.json")
        labels = checkpoints(folder)
        summary["flow_checkpoints"] = labels
        summary["transactions"] = [transaction_summary(tx) for tx in transactions(folder)]
        convergence_rows.extend(convergence(folder, name, meta, policies, network))
        flow_rows.extend(flow_evidence(folder, name, labels, policies))
        port_rows.extend(port_evidence(folder, name, labels))
    if not runs:
        parser.error("No integrated run manifests found.")
    args.out.mkdir(parents=True, exist_ok=True)
    for filename, rows, fallback in [
        ("convergence.csv", convergence_rows, ["run", "mode", "event", "result"]),
        ("flow-rules.csv", flow_rows, ["run", "checkpoint", "switch", "traffic", "packets", "bytes"]),
        ("port-deltas.csv", port_rows, ["run", "checkpoint", "switch", "port", "interval_s"]),
    ]:
        write_csv(args.out / filename, rows, list(rows[0]) if rows else fallback)
    (args.out / "run-index.json").write_text(json.dumps(runs, indent=2) + "\n", encoding="utf-8")
    if args.archive:
        archive = args.out / "selected-inputs.zip"
        with zipfile.ZipFile(archive, "w", compression=zipfile.ZIP_DEFLATED, compresslevel=9) as bundle:
            for run in runs:
                for name, digest in run["source_sha256"].items():
                    data = (source_folders[run["run"]] / name).read_bytes()
                    if hashlib.sha256(data).hexdigest() != digest:
                        raise RuntimeError(f"Input changed during extraction: {name}")
                    bundle.writestr(f"{run['run']}/{name}", data)
    print(f"{len(runs)} runs, {len(convergence_rows)} event rows, {len(flow_rows)} flow rows, {len(port_rows)} port rows")


if __name__ == "__main__":
    main()
