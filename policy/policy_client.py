#!/usr/bin/env python3
"""Northbound CLI client for inspecting routes and updating QoS policies.

Examples:
  python3 policy/policy_client.py status
  python3 policy/policy_client.py topology
  python3 policy/policy_client.py policies
  python3 policy/policy_client.py set interactive --max-rtt 5
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from typing import Any, Sequence
import urllib.error
import urllib.parse
import urllib.request


DEFAULT_URL = os.environ.get("SDN_POLICY_URL", "http://127.0.0.1:8080")
DEFAULT_TIMEOUT_S = 5.0


class PolicyClientError(RuntimeError):
    """Raised when an HTTP or transport error occurs against the policy API."""

    def __init__(self, message: str, status_code: int | None = None, payload: Any = None) -> None:
        super().__init__(message)
        self.status_code = status_code
        self.payload = payload


def request_json(
    base_url: str,
    method: str,
    path: str,
    payload: dict[str, Any] | None = None,
    *,
    timeout: float = DEFAULT_TIMEOUT_S,
) -> dict[str, Any]:
    """Send an HTTP request and decode the JSON response payload."""
    url = base_url.rstrip("/") + path
    headers = {"Accept": "application/json"}
    data: bytes | None = None
    # Attach UTF-8 JSON headers only when sending a request body (PUT / POST).
    if payload is not None:
        data = json.dumps(payload, allow_nan=False).encode("utf-8")
        headers["Content-Type"] = "application/json; charset=utf-8"

    req = urllib.request.Request(url, data=data, headers=headers, method=method.upper())
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            raw = resp.read().decode("utf-8")
            return json.loads(raw)
    except urllib.error.HTTPError as exc:
        # Surface the server's structured JSON error message cleanly on 4xx/5xx responses.
        try:
            raw = exc.read().decode("utf-8", errors="replace")
        finally:
            exc.close()
        try:
            err_payload = json.loads(raw)
            detail = err_payload.get("error", raw) if isinstance(err_payload, dict) else raw
        except json.JSONDecodeError:
            err_payload = raw
            detail = raw
        raise PolicyClientError(
            f"HTTP {exc.code} from {method.upper()} {path}: {detail}",
            status_code=exc.code,
            payload=err_payload,
        ) from exc
    except (urllib.error.URLError, OSError) as exc:
        raise PolicyClientError(
            f"Could not reach policy API at {url}: {exc}"
        ) from exc


def format_routes_summary(data: dict[str, Any]) -> str:
    """Format GET /routes or PUT /policies/{class_id} into a concise table."""
    lines = [
        f"Mode: {data.get('mode')} | B1 Locked: {data.get('b1_locked')} | mono_ts: {data.get('mono_ts')}",
        "-" * 92,
        f"{'Class':<13} {'Branch':<8} {'Path':<13} {'Status':<13} {'RTT(ms)':<9} {'Loss(%)':<9} {'Avail(Mbps)':<12} {'Moves'}",
        "-" * 92,
    ]
    classes = data.get("classes", {})
    for cid, info in classes.items():
        obs = info.get("observed_metrics") or {}
        # A dash means the controller has no measurement. Zero loss is a valid measurement and is displayed numerically.
        rtt = "-" if obs.get("p95_rtt_ms") is None else f"{obs['p95_rtt_ms']:.1f}"
        loss = "-" if obs.get("loss_pct") is None else f"{obs['loss_pct']:.2f}"
        bw = "-" if obs.get("avail_bw_mbps") is None else f"{obs['avail_bw_mbps']:.1f}"
        path_str = "-" if info.get("path") is None else str(info["path"])
        branch = info.get("branch_id") or "-"
        lines.append(
            f"{cid:<13} {branch:<8} {path_str:<13} {info.get('status', '-'):<13} "
            f"{rtt:<9} {loss:<9} {bw:<12} {info.get('switch_count', 0)}"
        )
        if info.get("unmet_constraints"):
            lines.append(f"  Unmet : {'; '.join(info['unmet_constraints'])}")
        if info.get("reason"):
            lines.append(f"  Reason: {info['reason']}")
    return "\n".join(lines)


def format_topology_summary(data: dict[str, Any]) -> str:
    """Format GET /topology into a readable summary for live-demo checks."""
    switches = data.get("switches", [])
    hosts = data.get("hosts", {})
    links = data.get("links", [])
    branches = data.get("branches", {})

    lines = [
        f"Topology snapshot (mono_ts: {data.get('mono_ts')})",
        f"Switches ({len(switches)}): {switches}",
        f"Hosts ({len(hosts)}): "
        + ", ".join(f"{info['host']}({ip}@s{info['dpid']}:{info['port']})" for ip, info in hosts.items()),
        "",
        f"Core Links ({len(links)}):",
    ]
    for item in links:
        state = "UP" if item.get("up") else "DOWN"
        lines.append(
            f"  {item['link']:<7} s{item['u']}:{item['u_port']} <-> s{item['v']}:{item['v_port']}  "
            f"bw={item['configured_bw_mbps']} Mbps  [{state}]"
        )

    lines.append("")
    lines.append("Branches:")
    for label, info in branches.items():
        rtt = "-" if info.get("p95_rtt_ms") is None else f"{info['p95_rtt_ms']:.1f} ms"
        loss = "-" if info.get("loss_pct") is None else f"{info['loss_pct']:.2f}%"
        freshness = "STALE" if info.get("stale") else "FRESH"
        state = "UP" if info.get("up") else "DOWN"
        lines.append(
            f"  {label:<4} nodes={info['nodes']} [{state}/{freshness}] "
            f"min_bw={info['min_configured_bw_mbps']} Mbps "
            f"(adm={info['admission_bw_mbps']} Mbps) "
            f"p95_rtt={rtt} loss={loss} samples={info.get('samples', 0)}"
        )
    return "\n".join(lines)


def format_policies_summary(data: dict[str, Any]) -> str:
    """Format GET /policies into a compact QoS threshold table."""
    lines = [
        f"Mode: {data.get('mode')} | Admission Budget Ratio: {data.get('admission_budget_ratio')}",
        "-" * 88,
        f"{'Class':<13} {'Demand(Mbps)':<13} {'MaxRTT(ms)':<12} {'MaxLoss(%)':<12} {'Primary':<18} {'Secondary'}",
        "-" * 88,
    ]
    for cid, cfg in data.get("classes", {}).items():
        lines.append(
            f"{cid:<13} {cfg['demand_mbps']:<13} {cfg['max_p95_rtt_ms']:<12} "
            f"{cfg['max_loss_pct']:<12} {cfg['primary_preference']:<18} {cfg['secondary_preference']}"
        )
    return "\n".join(lines)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="CLI client for Group 5 Topic 8 application-aware SDN policy API."
    )
    parser.add_argument(
        "--url",
        default=DEFAULT_URL,
        help=f"Base URL of the policy REST API (default: {DEFAULT_URL}).",
    )
    parser.add_argument(
        "--timeout",
        type=float,
        default=DEFAULT_TIMEOUT_S,
        help=f"HTTP request timeout in seconds (default: {DEFAULT_TIMEOUT_S}).",
    )
    parser.add_argument(
        "--json",
        dest="as_json",
        action="store_true",
        help="Print raw formatted JSON response.",
    )

    sub = parser.add_subparsers(dest="command", required=True)
    sub.add_parser("status", help="Inspect current routes, metrics, and status (GET /routes).")
    sub.add_parser("topology", help="Inspect discovered topology and branch probes (GET /topology).")
    sub.add_parser("policies", help="Inspect configured class QoS thresholds (GET /policies).")

    set_cmd = sub.add_parser(
        "set",
        help="Update editable QoS limits for a traffic class (PUT /policies/{class_id}).",
    )
    set_cmd.add_argument("class_id", help="Traffic class identifier (interactive, bulk, or sensor).")
    set_cmd.add_argument("--max-rtt", type=float, dest="max_p95_rtt_ms", help="Maximum p95 RTT in ms.")
    set_cmd.add_argument(
        "--max-loss", type=float, dest="max_loss_pct", help="Maximum packet loss percentage."
    )
    set_cmd.add_argument("--demand", type=float, dest="demand_mbps", help="Bandwidth demand in Mbps.")
    set_cmd.add_argument(
        "--min-goodput", type=float, dest="min_goodput_mbps", help="Minimum target goodput in Mbps."
    )
    set_cmd.add_argument(
        "--primary-preference",
        choices=["lowest_rtt", "lowest_loss", "highest_capacity"],
        help="Primary path preference criterion.",
    )
    set_cmd.add_argument(
        "--secondary-preference",
        choices=["lowest_rtt", "lowest_loss", "highest_capacity"],
        help="Secondary path preference criterion.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    try:
        if args.command == "status":
            data = request_json(args.url, "GET", "/routes", timeout=args.timeout)
            output = json.dumps(data, indent=2) if args.as_json else format_routes_summary(data)
        elif args.command == "topology":
            data = request_json(args.url, "GET", "/topology", timeout=args.timeout)
            output = json.dumps(data, indent=2) if args.as_json else format_topology_summary(data)
        elif args.command == "policies":
            data = request_json(args.url, "GET", "/policies", timeout=args.timeout)
            output = json.dumps(data, indent=2) if args.as_json else format_policies_summary(data)
        elif args.command == "set":
            # Collect only flags explicitly provided on the command line for PUT /policies/{class_id}.
            updates: dict[str, Any] = {}
            for field in (
                "max_p95_rtt_ms",
                "max_loss_pct",
                "demand_mbps",
                "min_goodput_mbps",
                "primary_preference",
                "secondary_preference",
            ):
                val = getattr(args, field)
                if val is not None:
                    updates[field] = val
            if not updates:
                parser.error(
                    "Specify at least one field to update (for example --max-rtt 5)."
                )
            encoded_id = urllib.parse.quote(args.class_id, safe="")
            data = request_json(
                args.url,
                "PUT",
                f"/policies/{encoded_id}",
                updates,
                timeout=args.timeout,
            )
            output = json.dumps(data, indent=2) if args.as_json else format_routes_summary(data)
        else:
            parser.error(f"Unknown command: {args.command}")
            return 2
    except PolicyClientError as exc:
        print(f"Error: {exc}", file=sys.stderr)
        return 1

    print(output)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
