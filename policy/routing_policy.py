"""Application-aware routing policy engine for MITS 5200G Group 5 (Topic 8).

Implements dynamic path discovery over the controller's live LLDP topology,
per-class QoS feasibility checks with an 80% admission capacity budget,
strict 4-tier lexicographical ranking across all distinct 3-class path
assignments, anti-flapping hysteresis, B0/B1/B2 comparison modes, Scenario 6
degraded-state reporting, and structured JSONL decision logging.
"""

from __future__ import annotations

from abc import ABC, abstractmethod
from copy import deepcopy
from datetime import datetime
from itertools import permutations, product
import json
import math
import os
from pathlib import Path
import time
from typing import Any, Callable


REPO_ROOT = Path(__file__).resolve().parents[1]
DEFAULT_CONFIG_DIR = REPO_ROOT / "config"
DEFAULT_DECISION_LOG = REPO_ROOT / "results" / "route_decisions.jsonl"

VALID_MODES = ("B0", "B1", "B2")
UDP_IP_PROTO = 17
EDITABLE_POLICY_FIELDS = frozenset(
    {
        "max_p95_rtt_ms",
        "max_loss_pct",
        "demand_mbps",
        "min_goodput_mbps",
        "primary_preference",
        "secondary_preference",
    }
)
IMMUTABLE_POLICY_FIELDS = frozenset(
    {
        "class_id",
        "cookie",
        "priority",
        "src_host",
        "dst_host",
        "src_ip",
        "dst_ip",
        "ip_proto",
        "dst_port",
    }
)
VALID_PREFERENCES = frozenset({"lowest_rtt", "lowest_loss", "highest_capacity"})
VALID_DIRECTIONS = frozenset({"both", "forward", "reverse"})
TERMINAL_MIGRATION_PHASES = frozenset({"idle", "complete", "failed", "aborted"})


def _canonical_edge(u_dpid: int, v_dpid: int) -> tuple[int, int]:
    """Return an undirected switch-DPID edge ordered from lower to higher."""
    return (u_dpid, v_dpid) if u_dpid <= v_dpid else (v_dpid, u_dpid)


def _wall_time_iso() -> str:
    """Return current local wall-clock timestamp in ISO-8601 format."""
    return datetime.now().astimezone().isoformat(timespec="milliseconds")


def _validate_non_negative_number(name: str, value: Any, *, allow_zero: bool = True) -> float:
    """Validate that a JSON input field is a finite real number."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        raise ValueError(f"Field '{name}' must be a finite number.")
    num = float(value)
    if not math.isfinite(num):
        raise ValueError(f"Field '{name}' must be a finite number.")
    if allow_zero and num < 0.0:
        raise ValueError(f"Field '{name}' must be >= 0.")
    if not allow_zero and num <= 0.0:
        raise ValueError(f"Field '{name}' must be > 0.")
    return num


class ControllerBridge(ABC):
    """Lightweight adapter isolating policy logic from the OS-Ken controller."""

    @abstractmethod
    def get_topology_snapshot(self) -> dict[str, Any]:
        """Return switch, link, host, and port-counter state from the controller."""

    @abstractmethod
    def get_confirmed_assignments(self) -> dict[str, str]:
        """Return the controller's currently confirmed class-to-branch mapping."""

    @abstractmethod
    def get_migration_status(self) -> dict[str, Any]:
        """Return the latest controller path-migration status dictionary."""

    @abstractmethod
    def is_switch_in_flight(self, class_id: str) -> bool:
        """Return True while a barrier-ordered switch is running for class_id."""

    @abstractmethod
    def apply_class_route(
        self,
        class_id: str,
        branch_id: str,
        path_nodes: list[int],
    ) -> float | None:
        """Request installation of a new path for class_id.

        Returns a barrier completion monotonic timestamp if synchronous, or
        None when the controller applies the change asynchronously.
        """


class MilestoneControllerBridge(ControllerBridge):
    """Bridge connecting RoutingPolicyEngine to Qingyuan's MilestoneController."""

    def __init__(self, controller: Any) -> None:
        self._controller = controller

    def get_topology_snapshot(self) -> dict[str, Any]:
        return self._controller.topology.snapshot()

    def get_confirmed_assignments(self) -> dict[str, str]:
        return dict(getattr(self._controller, "assignments", {}))

    def get_migration_status(self) -> dict[str, Any]:
        flows = getattr(self._controller, "flows", None)
        if flows is not None and hasattr(flows, "migration_status"):
            return flows.migration_status()
        return {"phase": "idle", "events": []}

    def is_switch_in_flight(self, class_id: str) -> bool:
        # Treat a class as in-flight while its Barrier/drain migration is active
        # or while a newer path request is still waiting in the controller queue.
        status = self.get_migration_status() or {}
        phase = status.get("phase", "idle")
        if phase not in TERMINAL_MIGRATION_PHASES and status.get("class_id") == class_id:
            return True
        pending = getattr(self._controller, "_pending_paths", {})
        return class_id in pending

    def apply_class_route(
        self,
        class_id: str,
        branch_id: str,
        path_nodes: list[int],
    ) -> float | None:
        del path_nodes  # MilestoneController resolves nodes from branch_id + live LLDP.
        mode = getattr(self._controller, "mode", "B2")
        source = getattr(self._controller, "assignment_source", "")
        # MilestoneController rejects queue_class_path() in fixed baseline modes.
        if mode == "B0" or source == "fixed_test_fixture":
            return None
        confirmed = self.get_confirmed_assignments()
        if confirmed.get(class_id) == branch_id:
            return None
        # Enqueue asynchronously onto the OS-Ken event loop; completion arrives later via Barrier.
        self._controller.queue_class_path(class_id, branch_id)
        return None


class FakeControllerBridge(ControllerBridge):
    """In-memory controller double for deterministic offline unit testing."""

    def __init__(
        self,
        scenarios_cfg: dict[str, Any],
        *,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._clock = clock
        self._dpid_by_name = {
            sw["name"]: int(sw["dpid"], 16) for sw in scenarios_cfg["switches"]
        }
        self.connected_switches: set[int] = set(self._dpid_by_name.values())
        self.hosts: list[dict[str, Any]] = []
        for item in scenarios_cfg["hosts"]:
            self.hosts.append(
                {
                    "ip": item["ip"].split("/")[0],
                    "name": item["name"],
                    "mac": item["mac"],
                    "dpid": self._dpid_by_name[item["switch"]],
                    "port": item["switch_port"],
                }
            )
        self.links: dict[tuple[int, int], dict[str, Any]] = {}
        for link in scenarios_cfg["core_links"]:
            u_dpid = self._dpid_by_name[link["u"]]
            v_dpid = self._dpid_by_name[link["v"]]
            edge = _canonical_edge(u_dpid, v_dpid)
            self.links[edge] = {
                "u": u_dpid,
                "u_port": link["u_port"],
                "v": v_dpid,
                "v_port": link["v_port"],
                "bw_mbps": float(link["bw_mbps"]),
                "up": True,
            }
        self.assignments: dict[str, str] = {}
        self.in_flight_classes: set[str] = set()
        self.applied_requests: list[tuple[str, str, list[int], float]] = []
        self._last_migration: dict[str, Any] = {"phase": "idle", "events": []}

    def set_link_up(self, u_dpid: int, v_dpid: int, is_up: bool) -> None:
        """Toggle an inter-switch link for failure and recovery unit tests."""
        edge = _canonical_edge(u_dpid, v_dpid)
        if edge in self.links:
            self.links[edge]["up"] = bool(is_up)

    def get_topology_snapshot(self) -> dict[str, Any]:
        active_links = [
            {
                "u": info["u"],
                "u_port": info["u_port"],
                "v": info["v"],
                "v_port": info["v_port"],
                "bw_mbps": info["bw_mbps"],
            }
            for info in self.links.values()
            if info["up"]
            and info["u"] in self.connected_switches
            and info["v"] in self.connected_switches
        ]
        active_links.sort(key=lambda item: (item["u"], item["v"]))
        return {
            "switches": sorted(self.connected_switches),
            "links": active_links,
            "hosts": deepcopy(self.hosts),
            "host_source": "configured",
            "port_counters": [],
        }

    def get_confirmed_assignments(self) -> dict[str, str]:
        return dict(self.assignments)

    def get_migration_status(self) -> dict[str, Any]:
        return deepcopy(self._last_migration)

    def is_switch_in_flight(self, class_id: str) -> bool:
        return class_id in self.in_flight_classes

    def apply_class_route(
        self,
        class_id: str,
        branch_id: str,
        path_nodes: list[int],
    ) -> float | None:
        now = self._clock()
        old_branch = self.assignments.get(class_id)
        self.assignments[class_id] = branch_id
        self.applied_requests.append((class_id, branch_id, list(path_nodes), now))
        self._last_migration = {
            "class_id": class_id,
            "old_branch": old_branch,
            "new_branch": branch_id,
            "phase": "complete",
            "failure": None,
            "events": [{"phase": "complete", "mono_ts": now, "confirmed_branch": branch_id}],
        }
        return now


class RoutingPolicyEngine:
    """Application-plane policy engine for dynamic path selection and REST state."""

    def __init__(
        self,
        bridge: ControllerBridge,
        *,
        policies_cfg: dict[str, Any] | None = None,
        scenarios_cfg: dict[str, Any] | None = None,
        policies_path: str | Path | None = None,
        scenarios_path: str | Path | None = None,
        decision_log_path: str | Path | None = DEFAULT_DECISION_LOG,
        mode: str | None = None,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.bridge = bridge
        self._clock = clock

        if policies_cfg is None:
            p_path = Path(policies_path) if policies_path else DEFAULT_CONFIG_DIR / "policies.json"
            with p_path.open("r", encoding="utf-8") as fh:
                policies_cfg = json.load(fh)
        if scenarios_cfg is None:
            s_path = Path(scenarios_path) if scenarios_path else DEFAULT_CONFIG_DIR / "scenarios.json"
            with s_path.open("r", encoding="utf-8") as fh:
                scenarios_cfg = json.load(fh)

        self._policies_cfg = deepcopy(policies_cfg)
        self._scenarios_cfg = deepcopy(scenarios_cfg)
        self.decision_log_path = Path(decision_log_path) if decision_log_path is not None else None

        # Resolve active routing mode: explicit argument > SDN_ROUTING_MODE env > policies.json.
        env_mode = os.environ.get("SDN_ROUTING_MODE")
        resolved_mode = (mode or env_mode or self._policies_cfg.get("mode", "B2")).strip().upper()
        if resolved_mode not in VALID_MODES:
            raise ValueError(f"Unsupported routing mode '{resolved_mode}'. Expected one of {VALID_MODES}.")
        self.mode: str = resolved_mode
        self.b1_locked: bool = False

        # Admission ratio (default 0.80) leaves 20% headroom to avoid queue build-up.
        self.admission_budget_ratio: float = float(
            self._policies_cfg.get("admission_budget_ratio", 0.8)
        )
        # Freshness limits determine when missing probe updates make a branch stale.
        freshness = self._policies_cfg.get("freshness_limits_s", {})
        self.rtt_freshness_s: float = float(freshness.get("rtt", 3.0))
        self.loss_freshness_s: float = float(freshness.get("loss", 6.0))

        # Anti-flapping timers: 2 consecutive violations, 5 s hold-down, 10 s recovery stability.
        hysteresis = self._policies_cfg.get("hysteresis", {})
        self.eval_interval_s: float = float(hysteresis.get("eval_interval_s", 1.0))
        self.consecutive_violations_to_move: int = int(
            hysteresis.get("consecutive_violations_to_move", 2)
        )
        self.elective_hold_down_s: float = float(hysteresis.get("elective_hold_down_s", 5.0))
        self.recovery_stable_s: float = float(hysteresis.get("recovery_stable_s", 10.0))

        self._dpid_by_switch: dict[str, int] = {
            sw["name"]: int(sw["dpid"], 16) for sw in self._scenarios_cfg["switches"]
        }
        self._switch_by_dpid: dict[int, str] = {
            dpid: name for name, dpid in self._dpid_by_switch.items()
        }

        # Display-only mapping from discovered node tuple -> branch label (e.g. (1,2,6) -> "P1").
        self._branch_label_by_nodes: dict[tuple[int, ...], str] = {}
        self._nodes_by_branch_label: dict[str, tuple[int, ...]] = {}
        for branch_id, info in self._policies_cfg.get("probe_branches", {}).items():
            nodes = tuple(int(n) for n in info["nodes"])
            self._branch_label_by_nodes[nodes] = branch_id
            self._nodes_by_branch_label[branch_id] = nodes

        # Initial core link profiles from scenarios.json (updated dynamically via POST /link-events).
        self._link_state: dict[tuple[int, int], dict[str, Any]] = {}
        self._edge_by_link_name: dict[str, tuple[int, int]] = {}
        for item in self._scenarios_cfg.get("core_links", []):
            u_dpid = self._dpid_by_switch[item["u"]]
            v_dpid = self._dpid_by_switch[item["v"]]
            edge = _canonical_edge(u_dpid, v_dpid)
            canonical_name = item["link_id"]
            self._link_state[edge] = {
                "link": canonical_name,
                "u": u_dpid,
                "u_port": int(item["u_port"]),
                "v": v_dpid,
                "v_port": int(item["v_port"]),
                "up": True,
                "bw_mbps": float(item["bw_mbps"]),
                "delay_ms": float(item["delay_ms"]),
                "loss_pct": float(item["loss_pct"]),
                "mono_ts": None,
            }
            self._edge_by_link_name[canonical_name] = edge
            self._edge_by_link_name[f"{item['v']}-{item['u']}"] = edge

        # Preserve configured class ordering for deterministic ranking and JSON output.
        self._class_order: list[str] = []
        self._classes: dict[str, dict[str, Any]] = {}
        self._class_state: dict[str, dict[str, Any]] = {}
        for item in self._policies_cfg.get("classes", []):
            cid = item["class_id"]
            self._class_order.append(cid)
            self._classes[cid] = deepcopy(item)
            self._class_state[cid] = {
                "path": None,
                "branch_id": None,
                "status": "INITIALIZING",
                "observed_metrics": {
                    "p95_rtt_ms": None,
                    "loss_pct": None,
                    "avail_bw_mbps": None,
                },
                "unmet_constraints": [],
                "reason": "Awaiting live topology and branch probe metrics.",
                "switch_count": 0,
                "consecutive_violations": 0,
                "last_switch_ts": None,
            }

        # Live probe snapshots indexed strictly by tuple(nodes) (never hardcoded to branch labels).
        self._probe_metrics: dict[tuple[int, ...], dict[str, Any]] = {}
        self._link_down_overrides: set[tuple[int, int]] = set()
        self._decision_history: list[dict[str, Any]] = []

    # ------------------------------------------------------------------
    # Public inspection methods
    # ------------------------------------------------------------------
    def get_policies_snapshot(self) -> dict[str, Any]:
        """Return current editable and read-only policy definitions per class."""
        return {
            "mode": self.mode,
            "b1_locked": self.b1_locked,
            "admission_budget_ratio": self.admission_budget_ratio,
            "classes": {cid: deepcopy(self._classes[cid]) for cid in self._class_order},
        }

    def get_topology_snapshot(self) -> dict[str, Any]:
        """Build the GET /topology JSON response matching the freeze contract."""
        now = self._clock()
        raw = self.bridge.get_topology_snapshot()
        switches = sorted(int(s) for s in raw.get("switches", []))
        discovered_links = raw.get("links", [])
        discovered_edges = self._discovered_edge_map(discovered_links)

        hosts_out: dict[str, dict[str, Any]] = {}
        raw_hosts = raw.get("hosts", [])
        if isinstance(raw_hosts, dict):
            for ip, info in sorted(raw_hosts.items()):
                hosts_out[ip] = {
                    "host": info.get("host") or info.get("name"),
                    "dpid": int(info["dpid"]),
                    "port": int(info["port"]),
                    "mac": info["mac"],
                }
        else:
            for info in sorted(raw_hosts, key=lambda item: item["ip"]):
                hosts_out[info["ip"]] = {
                    "host": info.get("host") or info.get("name"),
                    "dpid": int(info["dpid"]),
                    "port": int(info["port"]),
                    "mac": info["mac"],
                }

        links_out: list[dict[str, Any]] = []
        all_edges = sorted(set(self._link_state.keys()) | set(discovered_edges.keys()))
        for edge in all_edges:
            cfg_link = self._link_state.get(edge)
            live_link = discovered_edges.get(edge)
            is_up = (
                live_link is not None
                and edge not in self._link_down_overrides
                and (cfg_link["up"] if cfg_link is not None else True)
            )
            if cfg_link is not None:
                u_dpid = cfg_link["u"]
                v_dpid = cfg_link["v"]
                u_port = live_link["u_port"] if live_link else cfg_link["u_port"]
                v_port = live_link["v_port"] if live_link else cfg_link["v_port"]
                link_name = cfg_link["link"]
                bw_mbps = float(cfg_link["bw_mbps"])
            else:
                u_dpid = int(live_link["u"])
                v_dpid = int(live_link["v"])
                u_port = int(live_link["u_port"])
                v_port = int(live_link["v_port"])
                link_name = f"s{u_dpid}-s{v_dpid}"
                bw_mbps = float(live_link.get("bw_mbps") or 0.0)

            links_out.append(
                {
                    "link": link_name,
                    "u": u_dpid,
                    "u_port": u_port,
                    "v": v_dpid,
                    "v_port": v_port,
                    "up": is_up,
                    "configured_bw_mbps": round(bw_mbps, 3),
                }
            )

        path_metrics = self._build_path_metrics(switches, discovered_links, now)
        branches_out: dict[str, dict[str, Any]] = {}

        # Include all configured display branches plus any newly discovered paths.
        ordered_paths: list[tuple[int, ...]] = []
        seen: set[tuple[int, ...]] = set()
        for label in sorted(self._nodes_by_branch_label.keys()):
            nodes = self._nodes_by_branch_label[label]
            ordered_paths.append(nodes)
            seen.add(nodes)
        for nodes in sorted(path_metrics.keys()):
            if nodes not in seen:
                ordered_paths.append(nodes)
                seen.add(nodes)

        for nodes in ordered_paths:
            label = self._label_for_path(nodes)
            m = path_metrics.get(nodes)
            probe = self._probe_metrics.get(nodes)
            if m is not None:
                branches_out[label] = {
                    "nodes": list(nodes),
                    "up": m["up"],
                    "min_configured_bw_mbps": round(m["min_configured_bw_mbps"], 3),
                    "admission_bw_mbps": round(m["admission_bw_mbps"], 3),
                    "p95_rtt_ms": m["p95_rtt_ms"],
                    "loss_pct": m["loss_pct"],
                    "samples": m["samples"],
                    "stale": m["stale"],
                    "mono_ts": m["mono_ts"],
                }
            else:
                min_bw = self._path_min_bw(nodes, discovered_edges)
                branches_out[label] = {
                    "nodes": list(nodes),
                    "up": False,
                    "min_configured_bw_mbps": round(min_bw, 3),
                    "admission_bw_mbps": round(min_bw * self.admission_budget_ratio, 3),
                    "p95_rtt_ms": probe["p95_rtt_ms"] if probe else None,
                    "loss_pct": probe["loss_pct"] if probe else None,
                    "samples": probe["samples"] if probe else 0,
                    "stale": self._is_probe_stale(probe, now),
                    "mono_ts": probe["mono_ts"] if probe else None,
                }

        return {
            "mono_ts": round(now, 6),
            "switches": switches,
            "hosts": hosts_out,
            "links": links_out,
            "branches": branches_out,
        }

    def get_routes_snapshot(self) -> dict[str, Any]:
        """Build the GET /routes JSON response matching the freeze contract."""
        now = self._clock()
        classes_out: dict[str, dict[str, Any]] = {}
        for cid in self._class_order:
            st = self._class_state[cid]
            classes_out[cid] = {
                "path": list(st["path"]) if st["path"] is not None else None,
                "branch_id": st["branch_id"],
                "status": st["status"],
                "observed_metrics": deepcopy(st["observed_metrics"]),
                "unmet_constraints": list(st["unmet_constraints"]),
                "reason": st["reason"],
                "switch_count": st["switch_count"],
            }
        return {
            "mode": self.mode,
            "b1_locked": self.b1_locked,
            "mono_ts": round(now, 6),
            "classes": classes_out,
        }

    # ------------------------------------------------------------------
    # External event ingestion & policy mutation methods
    # ------------------------------------------------------------------
    def on_link_status_change(
        self,
        u_dpid: int,
        v_dpid: int,
        is_up: bool,
        mono_ts: float | None = None,
    ) -> dict[str, Any]:
        """Handle LLDP / port link-up or link-down notifications from controller."""
        edge = _canonical_edge(int(u_dpid), int(v_dpid))
        ts = self._clock() if mono_ts is None else float(mono_ts)
        if edge in self._link_state:
            self._link_state[edge]["up"] = bool(is_up)
            self._link_state[edge]["mono_ts"] = ts
        if is_up:
            self._link_down_overrides.discard(edge)
        else:
            self._link_down_overrides.add(edge)
        return self.evaluate_and_apply(trigger="link_status_change")

    def update_link_event(self, event: dict[str, Any]) -> dict[str, Any]:
        """Ingest verified tc readback from Asma's link_control.py (POST /link-events)."""
        if not isinstance(event, dict):
            raise ValueError("Link event payload must be a JSON object.")

        # Link events must never attempt to dictate a target replacement path.
        for forbidden in ("target_path", "backup_path", "new_path", "branch_id"):
            if forbidden in event:
                raise ValueError(f"Link events must not specify '{forbidden}'.")

        raw_link = event.get("link")
        if not isinstance(raw_link, str) or raw_link not in self._edge_by_link_name:
            valid = ", ".join(sorted(info["link"] for info in self._link_state.values()))
            raise ValueError(f"Unknown or missing link '{raw_link}'. Valid links: {valid}.")

        direction = event.get("direction", "both")
        if direction not in VALID_DIRECTIONS:
            raise ValueError(f"Invalid direction '{direction}'. Expected one of {sorted(VALID_DIRECTIONS)}.")

        if all(key not in event for key in ("bw_mbps", "delay_ms", "loss_pct")):
            raise ValueError("Link event must include at least one of bw_mbps, delay_ms, or loss_pct.")

        # Normalize link names in both directions (e.g. "s2-s1" -> canonical "s1-s2").
        edge = self._edge_by_link_name[raw_link]
        state = self._link_state[edge]
        bw_changed = False

        # Merge partial updates safely so unspecified link attributes keep their current values.
        if "bw_mbps" in event and event["bw_mbps"] is not None:
            new_bw = _validate_non_negative_number("bw_mbps", event["bw_mbps"], allow_zero=False)
            if abs(new_bw - state["bw_mbps"]) > 1e-6:
                bw_changed = True
            state["bw_mbps"] = new_bw

        if "delay_ms" in event and event["delay_ms"] is not None:
            state["delay_ms"] = _validate_non_negative_number("delay_ms", event["delay_ms"])

        if "loss_pct" in event and event["loss_pct"] is not None:
            new_loss = _validate_non_negative_number("loss_pct", event["loss_pct"])
            if new_loss > 100.0:
                raise ValueError("Field 'loss_pct' must be <= 100.")
            state["loss_pct"] = new_loss

        if "mono_ts" in event and event["mono_ts"] is not None:
            state["mono_ts"] = _validate_non_negative_number("mono_ts", event["mono_ts"])
        else:
            state["mono_ts"] = self._clock()

        # Capacity drops trigger immediate evaluation; delay/loss wait for measured probes.
        routes = (
            self.evaluate_and_apply(trigger="link_event")
            if bw_changed
            else self.get_routes_snapshot()
        )
        return {
            "accepted": True,
            "link": state["link"],
            "direction": direction,
            "bw_mbps": round(state["bw_mbps"], 3),
            "delay_ms": round(state["delay_ms"], 3),
            "loss_pct": round(state["loss_pct"], 3),
            "mono_ts": state["mono_ts"],
            "routes": routes,
        }

    def update_probe_metrics(self, metrics: dict[str, Any]) -> dict[str, Any]:
        """Ingest rolling 2 s RTT and 5 s loss snapshot from Fuyuan's probes.py."""
        if not isinstance(metrics, dict):
            raise ValueError("Probe metrics payload must be a JSON object.")

        raw_nodes = metrics.get("nodes")
        if (
            not isinstance(raw_nodes, list)
            or len(raw_nodes) < 2
            or any(isinstance(n, bool) or not isinstance(n, int) for n in raw_nodes)
        ):
            raise ValueError("Field 'nodes' must be a list of at least two switch DPIDs.")
        nodes = tuple(int(n) for n in raw_nodes)

        samples = metrics.get("samples")
        if isinstance(samples, bool) or not isinstance(samples, int) or samples < 0:
            raise ValueError("Field 'samples' must be a non-negative integer.")

        loss_pct = _validate_non_negative_number("loss_pct", metrics.get("loss_pct"))
        if loss_pct > 100.0:
            raise ValueError("Field 'loss_pct' must be <= 100.")

        # Accept p95_rtt_ms = null during 100% packet loss (samples == 0);
        # feasibility checking will safely reject the branch without crashing.
        raw_rtt = metrics.get("p95_rtt_ms")
        if raw_rtt is None:
            p95_rtt_ms: float | None = None
        else:
            p95_rtt_ms = _validate_non_negative_number("p95_rtt_ms", raw_rtt)

        raw_ts = metrics.get("mono_ts")
        mono_ts = (
            self._clock()
            if raw_ts is None
            else _validate_non_negative_number("mono_ts", raw_ts)
        )

        # Index probe state by the switch-node tuple rather than a hardcoded branch name.
        self._probe_metrics[nodes] = {
            "nodes": nodes,
            "branch_id": metrics.get("branch_id") or self._label_for_path(nodes),
            "p95_rtt_ms": round(p95_rtt_ms, 3) if p95_rtt_ms is not None else None,
            "loss_pct": round(loss_pct, 3),
            "samples": samples,
            "mono_ts": mono_ts,
            "rtt_mono_ts": mono_ts,
            "loss_mono_ts": mono_ts,
        }
        return {
            "accepted": True,
            "branch_id": self._label_for_path(nodes),
            "nodes": list(nodes),
            "mono_ts": mono_ts,
        }

    def update_class_policy(self, class_id: str, updates: dict[str, Any]) -> dict[str, Any]:
        """Update editable QoS fields for class_id and re-evaluate immediately."""
        if class_id not in self._classes:
            raise KeyError(f"Unknown class_id '{class_id}'.")
        if not isinstance(updates, dict) or not updates:
            raise ValueError("Policy update payload must be a non-empty JSON object.")

        validated: dict[str, Any] = {}
        for key, value in updates.items():
            if key in IMMUTABLE_POLICY_FIELDS:
                raise ValueError(f"Field '{key}' is immutable and cannot be modified via REST.")
            if key not in EDITABLE_POLICY_FIELDS:
                raise ValueError(
                    f"Unknown or unsupported policy field '{key}'. "
                    f"Editable fields: {sorted(EDITABLE_POLICY_FIELDS)}."
                )
            if key in ("primary_preference", "secondary_preference"):
                if not isinstance(value, str) or value not in VALID_PREFERENCES:
                    raise ValueError(
                        f"Field '{key}' must be one of {sorted(VALID_PREFERENCES)}."
                    )
                validated[key] = value
            elif key == "max_loss_pct":
                num = _validate_non_negative_number(key, value)
                if num > 100.0:
                    raise ValueError("Field 'max_loss_pct' must be <= 100.")
                validated[key] = num
            else:
                validated[key] = _validate_non_negative_number(key, value, allow_zero=False)

        before_state = deepcopy(self._class_state[class_id])
        self._classes[class_id].update(validated)

        # Bypass violation-count hysteresis so Scenario 6 responds immediately.
        routes = self.evaluate_and_apply(
            trigger="policy_update",
            bypass_hysteresis_class=class_id,
        )

        # If the update changed thresholds without triggering a route/status transition,
        # append a POLICY_UPDATED record so decision logs stay auditable.
        after_state = self._class_state[class_id]
        if (
            after_state["path"] == before_state["path"]
            and after_state["status"] == before_state["status"]
        ):
            self._append_decision_log(
                mono_ts=self._clock(),
                converged_mono_ts=None,
                event="POLICY_UPDATED",
                class_id=class_id,
                old_path=before_state["path"],
                new_path=after_state["path"],
                observed_metrics=after_state["observed_metrics"],
                backup_metrics=None,
                status=after_state["status"],
                unmet_constraints=after_state["unmet_constraints"],
                reason=f"Policy updated ({validated}); route retained on {after_state['branch_id']}.",
            )
        return routes

    # ------------------------------------------------------------------
    # Core periodic & event-driven evaluation
    # ------------------------------------------------------------------
    def evaluate_and_apply(
        self,
        trigger: str = "periodic",
        bypass_hysteresis_class: str | None = None,
    ) -> dict[str, Any]:
        """Evaluate path feasibility, rank assignments, apply hysteresis, and push routes."""
        now = self._clock()
        raw = self.bridge.get_topology_snapshot()
        switches = sorted(int(s) for s in raw.get("switches", []))
        discovered_links = raw.get("links", [])
        path_metrics = self._build_path_metrics(switches, discovered_links, now)
        discovered_paths = sorted(path_metrics.keys(), key=self._path_sort_key)

        if not discovered_paths:
            return self.get_routes_snapshot()

        if self.mode == "B0":
            self._evaluate_b0(discovered_paths, path_metrics, now)
            return self.get_routes_snapshot()

        # Check probe availability across discovered paths.
        fresh_paths = [p for p in discovered_paths if not path_metrics[p]["stale"]]
        all_initialized = all(self._class_state[c]["path"] is not None for c in self._class_order)

        # Scenario 1 independence: remain INITIALIZING until probes arrive.
        if not all_initialized:
            if self.mode == "B1" and len(fresh_paths) < len(discovered_paths):
                return self.get_routes_snapshot()
            if self.mode == "B2" and not fresh_paths:
                return self.get_routes_snapshot()

        # B1 mode: after initial lock, refresh metrics only and never switch routes.
        if self.mode == "B1" and self.b1_locked:
            self._refresh_locked_metrics(path_metrics)
            return self.get_routes_snapshot()

        # Compute per-class feasibility and failure reasons across all discovered paths.
        feasible_map: dict[str, list[tuple[int, ...]]] = {}
        reasons_map: dict[str, dict[tuple[int, ...], list[str]]] = {}
        for cid in self._class_order:
            cls_cfg = self._classes[cid]
            feasible_map[cid] = []
            reasons_map[cid] = {}
            for path in discovered_paths:
                unmet = self._check_feasibility(cls_cfg, path_metrics[path])
                reasons_map[cid][path] = unmet
                if not unmet:
                    feasible_map[cid].append(path)

        current_routes: dict[str, tuple[int, ...] | None] = {
            cid: self._class_state[cid]["path"] for cid in self._class_order
        }

        # Keep the current route in the joint plan until its quality violation is confirmed.
        # Moving a healthy class one check too early can occupy the only spare path.
        planning_paths = feasible_map.copy()
        if self.mode == "B2":
            for cid, path in current_routes.items():
                if path is None or path not in path_metrics or path in feasible_map[cid]:
                    continue
                state = self._class_state[cid]
                metrics = path_metrics[path]
                if (
                    state["status"] == "ACTIVE"
                    and cid != bypass_hysteresis_class
                    and metrics["up"]
                    and metrics["admission_bw_mbps"] >= self._classes[cid]["demand_mbps"]
                    and state["consecutive_violations"] + 1 < self.consecutive_violations_to_move
                ):
                    planning_paths[cid] = [*feasible_map[cid], path]

        # Rank candidate assignments using the frozen 4-tier order (allowing
        # capacity-checked UDP co-location when distinct branches cannot serve all classes).
        best_assignment, best_feasible_set = self._rank_distinct_assignments(
            discovered_paths=discovered_paths,
            path_metrics=path_metrics,
            feasible_map=planning_paths,
            current_routes=current_routes,
        )

        # Compute actual aggregate feasibility and detect classes vacating a branch for a non-shareable class.
        assigned_groups: dict[tuple[int, ...], list[str]] = {}
        for cid in self._class_order:
            assigned_groups.setdefault(best_assignment[cid], []).append(cid)

        # Apply hysteresis and push changes through the controller bridge.
        for cid in self._class_order:
            target_path = best_assignment[cid]
            cur_path = current_routes[cid]
            co_located = assigned_groups[target_path]
            shared_capacity_ok = True
            if len(co_located) > 1:
                total_demand = sum(float(self._classes[c]["demand_mbps"]) for c in co_located)
                all_udp = all(int(self._classes[c]["ip_proto"]) == UDP_IP_PROTO for c in co_located)
                shared_capacity_ok = (
                    all_udp
                    and total_demand <= float(path_metrics[target_path]["admission_bw_mbps"]) + 1e-9
                )

            displaced_by_rebalance = False
            if cur_path is not None and target_path != cur_path and cur_path in assigned_groups:
                incoming = [c for c in assigned_groups[cur_path] if c != cid]
                if incoming and (
                    int(self._classes[cid]["ip_proto"]) != UDP_IP_PROTO
                    or any(int(self._classes[c]["ip_proto"]) != UDP_IP_PROTO for c in incoming)
                ):
                    displaced_by_rebalance = True

            self._apply_class_decision(
                class_id=cid,
                target_path=target_path,
                # Use actual measurements and aggregate shared capacity when reporting status.
                target_is_feasible=(
                    target_path in feasible_map[cid]
                    and cid in best_feasible_set
                    and shared_capacity_ok
                ),
                path_metrics=path_metrics,
                reasons_map=reasons_map[cid],
                now=now,
                trigger=trigger,
                bypass_hysteresis=(bypass_hysteresis_class == cid),
                displaced_by_rebalance=displaced_by_rebalance,
            )

        # Lock B1 only after all branches have fresh probes and every class is installed.
        if (
            self.mode == "B1"
            and len(fresh_paths) == len(discovered_paths)
            and all(self._class_state[c]["path"] is not None for c in self._class_order)
        ):
            self.b1_locked = True

        return self.get_routes_snapshot()

    # ------------------------------------------------------------------
    # Internal evaluation helpers
    # ------------------------------------------------------------------
    def _evaluate_b0(
        self,
        discovered_paths: list[tuple[int, ...]],
        path_metrics: dict[tuple[int, ...], dict[str, Any]],
        now: float,
    ) -> None:
        """Route all three classes onto the single lowest-baseline-RTT path."""
        # Choose deterministically from discovered topology + baseline link delays.
        baseline_path = min(
            discovered_paths,
            key=lambda p: (self._path_baseline_rtt_ms(p), self._path_sort_key(p)),
        )
        branch_id = self._label_for_path(baseline_path)
        m = path_metrics[baseline_path]
        obs = self._observed_metrics_dict(m)

        for cid in self._class_order:
            st = self._class_state[cid]
            cls_cfg = self._classes[cid]
            unmet = [] if m["stale"] else self._check_feasibility(cls_cfg, m)
            if st["path"] is None:
                converged_ts = self.bridge.apply_class_route(cid, branch_id, list(baseline_path))
                st["path"] = baseline_path
                st["branch_id"] = branch_id
                st["status"] = "ACTIVE"
                st["observed_metrics"] = obs
                st["unmet_constraints"] = unmet
                st["reason"] = (
                    f"B0 single-path baseline: all classes share lowest-baseline-RTT path {branch_id}."
                )
                st["last_switch_ts"] = now
                self._append_decision_log(
                    mono_ts=now,
                    converged_mono_ts=converged_ts,
                    event="ROUTE_INITIALIZED",
                    class_id=cid,
                    old_path=None,
                    new_path=baseline_path,
                    observed_metrics=obs,
                    backup_metrics=None,
                    status="ACTIVE",
                    unmet_constraints=unmet,
                    reason=st["reason"],
                )
            else:
                # Never adapt in B0; only refresh observed metrics and unmet limits.
                cur_m = path_metrics.get(st["path"], m)
                st["observed_metrics"] = self._observed_metrics_dict(cur_m)
                st["unmet_constraints"] = (
                    [] if cur_m["stale"] else self._check_feasibility(cls_cfg, cur_m)
                )

    def _refresh_locked_metrics(
        self,
        path_metrics: dict[tuple[int, ...], dict[str, Any]],
    ) -> None:
        """Update observed metrics for locked B1 routes without switching paths."""
        for cid in self._class_order:
            st = self._class_state[cid]
            cur_path = st["path"]
            if cur_path is None or cur_path not in path_metrics:
                continue
            m = path_metrics[cur_path]
            st["observed_metrics"] = self._observed_metrics_dict(m)
            st["unmet_constraints"] = (
                [] if m["stale"] else self._check_feasibility(self._classes[cid], m)
            )
            if st["unmet_constraints"]:
                st["reason"] = (
                    f"B1 fixed mode locked on {st['branch_id']}; adaptation disabled "
                    f"({'; '.join(st['unmet_constraints'])})."
                )
            else:
                st["reason"] = f"B1 fixed mode locked on {st['branch_id']} (within targets)."

    def _apply_class_decision(
        self,
        *,
        class_id: str,
        target_path: tuple[int, ...],
        target_is_feasible: bool,
        path_metrics: dict[tuple[int, ...], dict[str, Any]],
        reasons_map: dict[tuple[int, ...], list[str]],
        now: float,
        trigger: str,
        bypass_hysteresis: bool,
        displaced_by_rebalance: bool = False,
    ) -> None:
        """Apply hysteresis, barrier re-entrancy guard, and route updates for one class."""
        st = self._class_state[class_id]
        cls_cfg = self._classes[class_id]
        cur_path = st["path"]
        cur_m = path_metrics.get(cur_path) if cur_path is not None else None
        target_m = path_metrics[target_path]

        # 1. Initial assignment (INITIALIZING -> ACTIVE or DEGRADED).
        if cur_path is None:
            target_branch = self._label_for_path(target_path)
            converged_ts = self.bridge.apply_class_route(class_id, target_branch, list(target_path))
            st["path"] = target_path
            st["branch_id"] = target_branch
            st["observed_metrics"] = self._observed_metrics_dict(target_m)
            st["last_switch_ts"] = now
            st["consecutive_violations"] = 0
            if target_is_feasible:
                st["status"] = "ACTIVE"
                st["unmet_constraints"] = []
                st["reason"] = self._format_feasible_reason(cls_cfg, target_branch, target_m)
                event_name = "ROUTE_INITIALIZED"
            else:
                st["status"] = "DEGRADED"
                st["unmet_constraints"] = self._summarize_infeasible(cls_cfg, reasons_map, path_metrics)
                st["reason"] = (
                    f"No feasible path for {class_id}; keeping best-effort forwarding on {target_branch} "
                    f"({'; '.join(st['unmet_constraints'])})."
                )
                event_name = "DEGRADED"
            self._append_decision_log(
                mono_ts=now,
                converged_mono_ts=converged_ts,
                event=event_name,
                class_id=class_id,
                old_path=None,
                new_path=target_path,
                observed_metrics=st["observed_metrics"],
                backup_metrics=None,
                status=st["status"],
                unmet_constraints=st["unmet_constraints"],
                reason=st["reason"],
            )
            return

        # Refresh current path metrics before deciding whether to keep or move.
        cur_obs = self._observed_metrics_dict(cur_m) if cur_m is not None else st["observed_metrics"]
        cur_up = cur_m is not None and cur_m["up"]
        cur_capacity_ok = (
            cur_m is not None and cur_m["admission_bw_mbps"] >= cls_cfg["demand_mbps"]
        )
        cur_unmet = (
            reasons_map.get(cur_path, ["Current path is down."])
            if cur_m is not None
            else ["Current path is down."]
        )
        cur_is_feasible = cur_up and cur_m is not None and not cur_m["stale"] and not cur_unmet

        # 2. No feasible path exists for this class (Scenario 6: DEGRADED).
        if not target_is_feasible:
            st["consecutive_violations"] = (
                self.consecutive_violations_to_move
                if (bypass_hysteresis or not cur_up or not cur_capacity_ok)
                else st["consecutive_violations"] + 1
            )
            if (
                not bypass_hysteresis
                and cur_up
                and cur_capacity_ok
                and st["status"] != "DEGRADED"
                and st["consecutive_violations"] < self.consecutive_violations_to_move
            ):
                # Wait for 2 consecutive violations on quality degradation before declaring DEGRADED.
                st["observed_metrics"] = cur_obs
                st["unmet_constraints"] = list(cur_unmet)
                st["reason"] = (
                    f"Violation {st['consecutive_violations']}/{self.consecutive_violations_to_move} "
                    f"on {st['branch_id']}: {'; '.join(cur_unmet)}."
                )
                return

            prev_status = st["status"]
            prev_path = cur_path
            unmet_summary = self._summarize_infeasible(cls_cfg, reasons_map, path_metrics)

            # Move best-effort path only if the current path is down or needed by a feasible class.
            converged_ts = None
            if target_path != cur_path and not self.bridge.is_switch_in_flight(class_id):
                target_branch = self._label_for_path(target_path)
                converged_ts = self.bridge.apply_class_route(
                    class_id, target_branch, list(target_path)
                )
                st["path"] = target_path
                st["branch_id"] = target_branch
                st["switch_count"] += 1
                st["last_switch_ts"] = now
                st["observed_metrics"] = self._observed_metrics_dict(target_m)
            else:
                st["observed_metrics"] = cur_obs

            st["status"] = "DEGRADED"
            st["unmet_constraints"] = unmet_summary
            st["reason"] = (
                f"No suitable path satisfies {class_id} ({'; '.join(unmet_summary)}); "
                f"retaining best-effort forwarding on {st['branch_id']}."
            )
            if prev_status != "DEGRADED" or st["path"] != prev_path or trigger == "policy_update":
                self._append_decision_log(
                    mono_ts=now,
                    converged_mono_ts=converged_ts,
                    event="DEGRADED",
                    class_id=class_id,
                    old_path=prev_path,
                    new_path=st["path"],
                    observed_metrics=cur_obs,
                    backup_metrics=(
                        self._observed_metrics_dict(target_m) if target_path != prev_path else None
                    ),
                    status="DEGRADED",
                    unmet_constraints=unmet_summary,
                    reason=st["reason"],
                )
            return

        # 3. Target path IS feasible and matches current path -> keep route cleanly.
        if target_path == cur_path:
            prev_status = st["status"]
            st["consecutive_violations"] = 0
            st["observed_metrics"] = self._observed_metrics_dict(target_m)
            st["unmet_constraints"] = []
            st["status"] = "ACTIVE"
            st["reason"] = self._format_feasible_reason(cls_cfg, st["branch_id"], target_m)
            if prev_status == "DEGRADED":
                self._append_decision_log(
                    mono_ts=now,
                    converged_mono_ts=None,
                    event="RECOVERED",
                    class_id=class_id,
                    old_path=cur_path,
                    new_path=target_path,
                    observed_metrics=st["observed_metrics"],
                    backup_metrics=None,
                    status="ACTIVE",
                    unmet_constraints=[],
                    reason=f"{class_id} recovered on {st['branch_id']} and now meets all targets.",
                )
            return

        # 4. Target path IS feasible and DIFFERS from current path -> evaluate hysteresis.
        # Barrier re-entrancy guard: never issue an overlapping switch for the same class.
        if self.bridge.is_switch_in_flight(class_id):
            st["observed_metrics"] = cur_obs
            st["unmet_constraints"] = list(cur_unmet)
            st["reason"] = (
                f"Switch already in flight for {class_id}; deferring move to "
                f"{self._label_for_path(target_path)}."
            )
            return

        immediate_reason: str | None = None
        if bypass_hysteresis:
            immediate_reason = "policy update"
        elif not cur_up:
            immediate_reason = "current link down"
        elif not cur_capacity_ok:
            immediate_reason = (
                f"admission capacity {cur_m['admission_bw_mbps']:.1f} Mbps < "
                f"demand {cls_cfg['demand_mbps']:.1f} Mbps"
            )
        elif st["status"] == "DEGRADED":
            immediate_reason = "recovery from DEGRADED state"
        elif displaced_by_rebalance:
            immediate_reason = "vacating branch for non-shareable class rebalance"

        should_switch = False
        reason_text = ""

        if immediate_reason is not None:
            should_switch = True
            reason_text = (
                f"Immediate move ({immediate_reason}): "
                f"{list(cur_path)} -> {list(target_path)} ({self._label_for_path(target_path)})."
            )
        elif not cur_is_feasible:
            # RTT or loss violation on current path: require N consecutive violations.
            st["consecutive_violations"] += 1
            if st["consecutive_violations"] >= self.consecutive_violations_to_move:
                should_switch = True
                reason_text = (
                    f"{'; '.join(cur_unmet)} for {st['consecutive_violations']} consecutive checks; "
                    f"moved {list(cur_path)} -> {list(target_path)} ({self._label_for_path(target_path)})."
                )
            else:
                st["observed_metrics"] = cur_obs
                st["unmet_constraints"] = list(cur_unmet)
                st["reason"] = (
                    f"Violation {st['consecutive_violations']}/{self.consecutive_violations_to_move} "
                    f"on {st['branch_id']}: {'; '.join(cur_unmet)}."
                )
                return
        else:
            # Current path is still feasible (elective move): enforce hold-down.
            st["consecutive_violations"] = 0
            elapsed = (
                float("inf")
                if st["last_switch_ts"] is None
                else (now - st["last_switch_ts"])
            )
            if elapsed < max(self.elective_hold_down_s, self.recovery_stable_s):
                st["observed_metrics"] = cur_obs
                st["unmet_constraints"] = []
                st["reason"] = (
                    f"Holding feasible route on {st['branch_id']} during stability window "
                    f"({elapsed:.1f} s)."
                )
                return
            should_switch = True
            reason_text = (
                f"Elective rebalance after stability window: "
                f"{list(cur_path)} -> {list(target_path)} ({self._label_for_path(target_path)})."
            )

        if should_switch:
            prev_status = st["status"]
            target_branch = self._label_for_path(target_path)
            converged_ts = self.bridge.apply_class_route(class_id, target_branch, list(target_path))
            st["path"] = target_path
            st["branch_id"] = target_branch
            st["status"] = "ACTIVE"
            st["observed_metrics"] = self._observed_metrics_dict(target_m)
            st["unmet_constraints"] = []
            st["switch_count"] += 1
            st["consecutive_violations"] = 0
            st["last_switch_ts"] = now
            st["reason"] = reason_text

            event_name = "RECOVERED" if prev_status == "DEGRADED" else "ROUTE_CHANGED"
            self._append_decision_log(
                mono_ts=now,
                converged_mono_ts=converged_ts,
                event=event_name,
                class_id=class_id,
                old_path=cur_path,
                new_path=target_path,
                observed_metrics=cur_obs,
                backup_metrics=self._observed_metrics_dict(target_m),
                status="ACTIVE",
                unmet_constraints=[],
                reason=reason_text,
            )

    # ------------------------------------------------------------------
    # Strict 4-tier 24-assignment ranker
    # ------------------------------------------------------------------
    def _rank_distinct_assignments(
        self,
        *,
        discovered_paths: list[tuple[int, ...]],
        path_metrics: dict[tuple[int, ...], dict[str, Any]],
        feasible_map: dict[str, list[tuple[int, ...]]],
        current_routes: dict[str, tuple[int, ...] | None],
    ) -> tuple[dict[str, tuple[int, ...]], set[str]]:
        """Rank candidate 3-class path tuples using the 4-tier lexicographical order.

        Distinct paths are strictly preferred whenever they achieve the same number of
        feasible classes. Lightweight UDP classes (ip_proto == 17) may share a branch
        when their combined bandwidth fits inside the branch admission budget and sharing
        increases the number of feasible classes served (for example, during concurrent
        multi-link degradation). TCP bulk flows never share a branch with UDP while at
        least two branches are up.

        Priority order (lexicographical):
          1. Maximize number of feasible classes served.
          2. Minimize migrations of classes whose current path is still feasible.
          2b. Prefer distinct branches over shared UDP branches (0 < 1).
          3. Minimize sum of per-class preference ranks.
          4. Deterministic tie-break by lowest middle switch DPIDs (2 < 3 < 4 < 5).
        """
        # Precompute each class's preference rank (0 = best) across all discovered paths.
        num_classes = len(self._class_order)
        pref_ranks: dict[str, dict[tuple[int, ...], int]] = {}
        for cid in self._class_order:
            ordered = sorted(
                discovered_paths,
                key=lambda p: self._preference_sort_key(self._classes[cid], p, path_metrics[p]),
            )
            pref_ranks[cid] = {p: idx for idx, p in enumerate(ordered)}

        # Track which classes are already healthy on their current path so Tier 2
        # avoids displacing them (for example, keeping sensor on P3 during Scenario 4).
        feasible_sets = {cid: set(feasible_map[cid]) for cid in self._class_order}
        still_feasible_current = {
            cid: (
                current_routes[cid] is not None
                and current_routes[cid] in feasible_sets[cid]
            )
            for cid in self._class_order
        }

        # Enumerate all distinct assignments plus capacity-checked UDP-only co-locations.
        candidate_tuples: list[tuple[tuple[int, ...], ...]] = []
        if len(discovered_paths) >= 2:
            for combo in product(discovered_paths, repeat=num_classes):
                groups: dict[tuple[int, ...], list[str]] = {}
                for idx, cid in enumerate(self._class_order):
                    groups.setdefault(combo[idx], []).append(cid)

                valid_combo = True
                for path, cids in groups.items():
                    if len(cids) <= 1:
                        continue
                    # Only UDP classes may share a branch, and only if aggregate demand fits admission capacity.
                    if any(int(self._classes[c]["ip_proto"]) != UDP_IP_PROTO for c in cids):
                        valid_combo = False
                        break
                    total_demand = sum(float(self._classes[c]["demand_mbps"]) for c in cids)
                    if total_demand > float(path_metrics[path]["admission_bw_mbps"]) + 1e-9:
                        valid_combo = False
                        break
                if valid_combo:
                    candidate_tuples.append(combo)

        if not candidate_tuples:
            if len(discovered_paths) >= num_classes:
                candidate_tuples = list(permutations(discovered_paths, num_classes))
            else:
                candidate_tuples = [
                    tuple(discovered_paths[i % len(discovered_paths)] for i in range(num_classes))
                ]

        best_key: tuple[Any, ...] | None = None
        best_tuple: tuple[tuple[int, ...], ...] | None = None
        best_feasible_set: set[str] = set()

        for combo in candidate_tuples:
            assigned_feasible: set[str] = set()
            still_feasible_migrations = 0
            degraded_migrations = 0
            pref_rank_sum = 0
            dpid_tiebreak: list[tuple[int, ...]] = []

            path_groups: dict[tuple[int, ...], list[str]] = {}
            for idx, cid in enumerate(self._class_order):
                path_groups.setdefault(combo[idx], []).append(cid)
            shared_count = num_classes - len(path_groups)

            for idx, cid in enumerate(self._class_order):
                path = combo[idx]
                cur = current_routes[cid]
                co_located = path_groups[path]
                shared_ok = True
                if len(co_located) > 1:
                    total_demand = sum(float(self._classes[c]["demand_mbps"]) for c in co_located)
                    all_udp = all(
                        int(self._classes[c]["ip_proto"]) == UDP_IP_PROTO for c in co_located
                    )
                    shared_ok = (
                        all_udp
                        and total_demand <= float(path_metrics[path]["admission_bw_mbps"]) + 1e-9
                    )

                if path in feasible_sets[cid] and shared_ok:
                    assigned_feasible.add(cid)
                    pref_rank_sum += pref_ranks[cid][path]
                else:
                    # Keep degraded classes stable on their current path when free.
                    if cur is not None and cur in path_metrics and path != cur:
                        degraded_migrations += 1
                    pref_rank_sum += pref_ranks[cid][path]

                if still_feasible_current[cid] and path != cur:
                    still_feasible_migrations += 1

                middle_nodes = path[1:-1] if len(path) > 2 else path
                dpid_tiebreak.append(middle_nodes)

            # Compare tuples left to right: maximize feasible classes first, then protect healthy routes,
            # then prefer distinct branches over UDP co-location before preferences and DPID tie-breaking.
            score_key = (
                -len(assigned_feasible),       # Tier 1: maximize feasible classes served
                still_feasible_migrations,     # Tier 2: minimize moves of still-feasible classes
                shared_count,                  # Tier 2b: prefer distinct branches (0 < 1)
                degraded_migrations,           # Keep degraded class on current path if spare
                pref_rank_sum,                 # Tier 3: minimize sum of per-class preference ranks
                tuple(dpid_tiebreak),          # Tier 4: lowest middle switch DPID (2 < 3 < 4 < 5)
            )
            if best_key is None or score_key < best_key:
                best_key = score_key
                best_tuple = combo
                best_feasible_set = assigned_feasible

        assert best_tuple is not None
        assignment = {
            cid: best_tuple[idx] for idx, cid in enumerate(self._class_order)
        }
        return assignment, best_feasible_set

    # ------------------------------------------------------------------
    # Topology, feasibility, preference & logging utilities
    # ------------------------------------------------------------------
    def _discovered_edge_map(
        self, discovered_links: list[dict[str, Any]]
    ) -> dict[tuple[int, int], dict[str, Any]]:
        edges: dict[tuple[int, int], dict[str, Any]] = {}
        for item in discovered_links:
            u_dpid = int(item["u"])
            v_dpid = int(item["v"])
            edge = _canonical_edge(u_dpid, v_dpid)
            if edge in self._link_down_overrides:
                continue
            edges[edge] = item
        return edges

    def _discover_simple_paths(
        self,
        switches: list[int],
        discovered_edges: dict[tuple[int, int], dict[str, Any]],
        src_dpid: int = 1,
        dst_dpid: int = 6,
    ) -> list[tuple[int, ...]]:
        """Enumerate all loop-free simple paths from src_dpid to dst_dpid via DFS."""
        switch_set = set(switches)
        if src_dpid not in switch_set or dst_dpid not in switch_set:
            return []

        # Build an undirected adjacency list from live LLDP links and connected switches.
        adjacency: dict[int, list[int]] = {dpid: [] for dpid in switches}
        for u_dpid, v_dpid in discovered_edges:
            if u_dpid in switch_set and v_dpid in switch_set:
                adjacency[u_dpid].append(v_dpid)
                adjacency[v_dpid].append(u_dpid)
        for neighbours in adjacency.values():
            neighbours.sort()

        # Iterative DFS discovers all loop-free paths from ingress (s1) to egress (s6).
        found: list[tuple[int, ...]] = []
        stack: list[tuple[int, list[int]]] = [(src_dpid, [src_dpid])]
        while stack:
            node, path = stack.pop()
            if node == dst_dpid:
                found.append(tuple(path))
                continue
            for nxt in reversed(adjacency.get(node, [])):
                if nxt not in path:
                    stack.append((nxt, path + [nxt]))
        found.sort(key=self._path_sort_key)
        return found

    def _build_path_metrics(
        self,
        switches: list[int],
        discovered_links: list[dict[str, Any]],
        now: float,
    ) -> dict[tuple[int, ...], dict[str, Any]]:
        discovered_edges = self._discovered_edge_map(discovered_links)
        paths = self._discover_simple_paths(switches, discovered_edges, src_dpid=1, dst_dpid=6)
        metrics: dict[tuple[int, ...], dict[str, Any]] = {}
        for path in paths:
            min_bw = self._path_min_bw(path, discovered_edges)
            admission_bw = round(min_bw * self.admission_budget_ratio, 3)
            probe = self._probe_metrics.get(path)
            stale = self._is_probe_stale(probe, now)
            metrics[path] = {
                "nodes": path,
                "branch_id": self._label_for_path(path),
                "up": True,
                "min_configured_bw_mbps": min_bw,
                "admission_bw_mbps": admission_bw,
                "p95_rtt_ms": probe["p95_rtt_ms"] if probe else None,
                "loss_pct": probe["loss_pct"] if probe else None,
                "samples": probe["samples"] if probe else 0,
                "stale": stale,
                "mono_ts": probe["mono_ts"] if probe else None,
            }
        return metrics

    def _path_min_bw(
        self,
        path: tuple[int, ...],
        discovered_edges: dict[tuple[int, int], dict[str, Any]],
    ) -> float:
        bws: list[float] = []
        for u_dpid, v_dpid in zip(path, path[1:]):
            edge = _canonical_edge(u_dpid, v_dpid)
            if edge in self._link_state:
                bws.append(float(self._link_state[edge]["bw_mbps"]))
            elif edge in discovered_edges and discovered_edges[edge].get("bw_mbps") is not None:
                bws.append(float(discovered_edges[edge]["bw_mbps"]))
        return min(bws) if bws else 0.0

    def _path_baseline_rtt_ms(self, path: tuple[int, ...]) -> float:
        """Estimate baseline round-trip delay from configured link delays (for B0 selection)."""
        one_way_ms = 0.0
        for u_dpid, v_dpid in zip(path, path[1:]):
            edge = _canonical_edge(u_dpid, v_dpid)
            if edge in self._link_state:
                one_way_ms += float(self._link_state[edge]["delay_ms"])
            else:
                one_way_ms += 1000.0
        access_delay = float(self._scenarios_cfg.get("access_link_defaults", {}).get("delay_ms", 0.25))
        return 2.0 * (one_way_ms + 2.0 * access_delay)

    def _is_probe_stale(self, probe: dict[str, Any] | None, now: float) -> bool:
        if probe is None:
            return True
        rtt_age = now - float(probe["rtt_mono_ts"])
        loss_age = now - float(probe["loss_mono_ts"])
        return rtt_age > self.rtt_freshness_s or loss_age > self.loss_freshness_s

    def _check_feasibility(
        self,
        cls_cfg: dict[str, Any],
        path_m: dict[str, Any],
    ) -> list[str]:
        """Return a list of violated constraints; empty list means feasible."""
        unmet: list[str] = []
        if not path_m["up"]:
            unmet.append("path down")
            return unmet
        if path_m["stale"]:
            unmet.append("stale probe metrics")
            return unmet

        # 1) Check the 80% admission capacity budget against class bandwidth demand.
        if path_m["admission_bw_mbps"] < float(cls_cfg["demand_mbps"]):
            unmet.append(
                f"admission_bw_mbps ({path_m['admission_bw_mbps']:.1f} < {cls_cfg['demand_mbps']:.1f})"
            )

        # 2) Check rolling 2 s probe p95 RTT against the class latency limit.
        rtt = path_m["p95_rtt_ms"]
        max_rtt = float(cls_cfg["max_p95_rtt_ms"])
        if rtt is None:
            unmet.append(f"p95_rtt_ms unavailable (limit {max_rtt:.1f} ms)")
        elif rtt > max_rtt:
            unmet.append(f"p95_rtt_ms ({rtt:.1f} > {max_rtt:.1f})")

        # 3) Check rolling 5 s probe forward loss against the class reliability limit.
        loss = path_m["loss_pct"]
        max_loss = float(cls_cfg["max_loss_pct"])
        if loss is None:
            unmet.append(f"loss_pct unavailable (limit {max_loss:.2f}%)")
        elif loss > max_loss:
            unmet.append(f"loss_pct ({loss:.2f} > {max_loss:.2f})")

        return unmet

    def _preference_sort_key(
        self,
        cls_cfg: dict[str, Any],
        path: tuple[int, ...],
        path_m: dict[str, Any],
    ) -> tuple[float, float, tuple[int, ...]]:
        primary = self._metric_for_preference(cls_cfg["primary_preference"], path_m)
        secondary = self._metric_for_preference(cls_cfg["secondary_preference"], path_m)
        middle = path[1:-1] if len(path) > 2 else path
        return (primary, secondary, middle)

    @staticmethod
    def _metric_for_preference(preference: str, path_m: dict[str, Any]) -> float:
        if preference == "lowest_rtt":
            return float("inf") if path_m["p95_rtt_ms"] is None else float(path_m["p95_rtt_ms"])
        if preference == "lowest_loss":
            return float("inf") if path_m["loss_pct"] is None else float(path_m["loss_pct"])
        if preference == "highest_capacity":
            return -float(path_m["admission_bw_mbps"])
        return 0.0

    @staticmethod
    def _observed_metrics_dict(path_m: dict[str, Any]) -> dict[str, Any]:
        return {
            "p95_rtt_ms": path_m["p95_rtt_ms"],
            "loss_pct": path_m["loss_pct"],
            "avail_bw_mbps": round(float(path_m["admission_bw_mbps"]), 3),
        }

    def _label_for_path(self, path: tuple[int, ...]) -> str:
        if path in self._branch_label_by_nodes:
            return self._branch_label_by_nodes[path]
        return "-".join(f"s{dpid}" for dpid in path)

    @staticmethod
    def _path_sort_key(path: tuple[int, ...]) -> tuple[int, tuple[int, ...]]:
        middle = path[1:-1] if len(path) > 2 else path
        return (len(path), middle)

    def _format_feasible_reason(
        self,
        cls_cfg: dict[str, Any],
        branch_id: str,
        path_m: dict[str, Any],
    ) -> str:
        pref = cls_cfg["primary_preference"]
        if pref == "lowest_rtt":
            return (
                f"Feasible on {branch_id} with lowest p95 RTT "
                f"({path_m['p95_rtt_ms']:.1f} ms <= {cls_cfg['max_p95_rtt_ms']:.1f} ms)"
            )
        if pref == "highest_capacity":
            return (
                f"Feasible on {branch_id} with highest admission capacity "
                f"({path_m['admission_bw_mbps']:.1f} Mbps >= {cls_cfg['demand_mbps']:.1f} Mbps)"
            )
        return (
            f"Feasible on {branch_id} with lowest loss "
            f"({path_m['loss_pct']:.2f}% <= {cls_cfg['max_loss_pct']:.2f}%)"
        )

    def _summarize_infeasible(
        self,
        cls_cfg: dict[str, Any],
        reasons_map: dict[tuple[int, ...], list[str]],
        path_metrics: dict[tuple[int, ...], dict[str, Any]],
    ) -> list[str]:
        """Produce clear, concise violated constraint descriptions across all branches."""
        summary: list[str] = []
        fresh = [m for m in path_metrics.values() if m["up"] and not m["stale"]]
        if not fresh:
            return ["no up branches with fresh probe metrics"]

        valid_rtts = [m["p95_rtt_ms"] for m in fresh if m["p95_rtt_ms"] is not None]
        if not valid_rtts:
            summary.append("p95_rtt_ms unavailable on all branches")
        elif min(valid_rtts) > float(cls_cfg["max_p95_rtt_ms"]):
            summary.append(
                f"max_p95_rtt_ms: min observed {min(valid_rtts):.1f} ms > "
                f"limit {cls_cfg['max_p95_rtt_ms']:.1f} ms"
            )

        valid_losses = [m["loss_pct"] for m in fresh if m["loss_pct"] is not None]
        if valid_losses and min(valid_losses) > float(cls_cfg["max_loss_pct"]):
            summary.append(
                f"max_loss_pct: min observed {min(valid_losses):.2f}% > "
                f"limit {cls_cfg['max_loss_pct']:.2f}%"
            )

        max_bw = max(m["admission_bw_mbps"] for m in fresh)
        if max_bw < float(cls_cfg["demand_mbps"]):
            summary.append(
                f"demand_mbps: max admission {max_bw:.1f} Mbps < "
                f"demand {cls_cfg['demand_mbps']:.1f} Mbps"
            )

        if not summary:
            # Combined constraints failed (no single path satisfies all three simultaneously).
            for path, unmet in sorted(reasons_map.items()):
                detail = ", ".join(unmet) if unmet else "occupied by another class"
                summary.append(f"{self._label_for_path(path)}: {detail}")
        return summary

    def _append_decision_log(
        self,
        *,
        mono_ts: float,
        converged_mono_ts: float | None,
        event: str,
        class_id: str,
        old_path: tuple[int, ...] | None,
        new_path: tuple[int, ...] | None,
        observed_metrics: dict[str, Any],
        backup_metrics: dict[str, Any] | None,
        status: str,
        unmet_constraints: list[str],
        reason: str,
    ) -> None:
        """Append one JSON line per route or status transition (never idle ticks)."""
        record = {
            "mono_ts": round(mono_ts, 6),
            "wall_time": _wall_time_iso(),
            "converged_mono_ts": (
                round(converged_mono_ts, 6) if converged_mono_ts is not None else None
            ),
            "event": event,
            "class_id": class_id,
            "old_path": list(old_path) if old_path is not None else None,
            "new_path": list(new_path) if new_path is not None else None,
            "observed_metrics": deepcopy(observed_metrics),
            "backup_metrics": deepcopy(backup_metrics) if backup_metrics is not None else None,
            "status": status,
            "unmet_constraints": list(unmet_constraints),
            "reason": reason,
        }
        self._decision_history.append(record)
        if self.decision_log_path is not None:
            self.decision_log_path.parent.mkdir(parents=True, exist_ok=True)
            with self.decision_log_path.open("a", encoding="utf-8") as fh:
                fh.write(json.dumps(record, allow_nan=False) + "\n")
