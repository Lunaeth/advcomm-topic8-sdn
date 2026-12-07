"""Unit tests for policy/routing_policy.py covering Scenarios 1-6 and B0/B1/B2."""

from __future__ import annotations

import json
from pathlib import Path
import tempfile
import unittest

from policy.routing_policy import (
    FakeControllerBridge,
    MilestoneControllerBridge,
    RoutingPolicyEngine,
)


REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"


class FakeClock:
    """Deterministic monotonic clock for hysteresis and freshness tests."""

    def __init__(self, initial: float = 1000.0) -> None:
        self.now = initial

    def __call__(self) -> float:
        return self.now

    def advance(self, seconds: float) -> float:
        self.now += seconds
        return self.now


class MockMilestoneController:
    """Minimal duck-typed stand-in matching Qingyuan's MilestoneController API."""

    def __init__(self, fake_bridge: FakeControllerBridge, mode: str = "B2") -> None:
        self._fake = fake_bridge
        self.mode = mode
        self.assignment_source = "awaiting_policy"
        self.assignments: dict[str, str] = {}
        self._pending_paths: dict[str, str] = {}
        self.queued_calls: list[tuple[str, str]] = []
        self.topology = self
        self.flows = self
        self._migration = {"phase": "idle", "events": []}

    def snapshot(self) -> dict:
        return self._fake.get_topology_snapshot()

    def migration_status(self) -> dict:
        return dict(self._migration)

    def queue_class_path(self, class_id: str, branch: str) -> None:
        self.queued_calls.append((class_id, branch))
        self._pending_paths[class_id] = branch


class RoutingPolicyEngineTest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.log_path = Path(self.tmp_dir.name) / "route_decisions.jsonl"
        with (CONFIG_DIR / "policies.json").open("r", encoding="utf-8") as fh:
            self.policies_cfg = json.load(fh)
        with (CONFIG_DIR / "scenarios.json").open("r", encoding="utf-8") as fh:
            self.scenarios_cfg = json.load(fh)
        self.clock = FakeClock(1000.0)

    def tearDown(self) -> None:
        self.tmp_dir.cleanup()

    def _make_engine(self, mode: str = "B2") -> tuple[RoutingPolicyEngine, FakeControllerBridge]:
        bridge = FakeControllerBridge(self.scenarios_cfg, clock=self.clock)
        engine = RoutingPolicyEngine(
            bridge,
            policies_cfg=self.policies_cfg,
            scenarios_cfg=self.scenarios_cfg,
            decision_log_path=self.log_path,
            mode=mode,
            clock=self.clock,
        )
        return engine, bridge

    def _feed_baseline_probes(
        self,
        engine: RoutingPolicyEngine,
        *,
        overrides: dict[str, dict] | None = None,
    ) -> None:
        base = {
            "P1": {"nodes": [1, 2, 6], "p95_rtt_ms": 9.2, "loss_pct": 0.45, "samples": 200},
            "P2": {"nodes": [1, 3, 6], "p95_rtt_ms": 49.0, "loss_pct": 0.0, "samples": 200},
            "P3": {"nodes": [1, 4, 6], "p95_rtt_ms": 13.1, "loss_pct": 0.0, "samples": 200},
            "P4": {"nodes": [1, 5, 6], "p95_rtt_ms": 21.2, "loss_pct": 0.0, "samples": 200},
        }
        if overrides:
            for branch_id, patch in overrides.items():
                base[branch_id].update(patch)
        now = self.clock()
        for branch_id, item in base.items():
            payload = dict(item)
            payload["branch_id"] = branch_id
            payload["mono_ts"] = now
            engine.update_probe_metrics(payload)

    def _read_decision_log(self) -> list[dict]:
        if not self.log_path.exists():
            return []
        return [
            json.loads(line)
            for line in self.log_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]

    # ------------------------------------------------------------------
    # Scenario 1 & 2: Startup independence + initial static separation
    # ------------------------------------------------------------------
    def test_scenario1_initializing_before_probes(self) -> None:
        engine, bridge = self._make_engine(mode="B2")
        routes = engine.evaluate_and_apply(trigger="periodic")

        self.assertEqual(routes["mode"], "B2")
        self.assertFalse(routes["b1_locked"])
        for cid in ("interactive", "bulk", "sensor"):
            self.assertEqual(routes["classes"][cid]["status"], "INITIALIZING")
            self.assertIsNone(routes["classes"][cid]["path"])
        self.assertEqual(bridge.applied_requests, [])
        self.assertEqual(self._read_decision_log(), [])

    def test_initial_static_separation_p1_p2_p3(self) -> None:
        engine, bridge = self._make_engine(mode="B2")
        self._feed_baseline_probes(engine)
        routes = engine.evaluate_and_apply(trigger="periodic")

        self.assertEqual(routes["classes"]["interactive"]["branch_id"], "P1")
        self.assertEqual(routes["classes"]["interactive"]["path"], [1, 2, 6])
        self.assertEqual(routes["classes"]["bulk"]["branch_id"], "P2")
        self.assertEqual(routes["classes"]["bulk"]["path"], [1, 3, 6])
        self.assertEqual(routes["classes"]["sensor"]["branch_id"], "P3")
        self.assertEqual(routes["classes"]["sensor"]["path"], [1, 4, 6])
        for cid in ("interactive", "bulk", "sensor"):
            self.assertEqual(routes["classes"][cid]["status"], "ACTIVE")
            self.assertEqual(routes["classes"][cid]["switch_count"], 0)

        self.assertEqual(bridge.assignments, {"interactive": "P1", "bulk": "P2", "sensor": "P3"})

        # Subsequent steady ticks must NOT write idle records to route_decisions.jsonl.
        initial_log_count = len(self._read_decision_log())
        self.assertEqual(initial_log_count, 3)
        for _ in range(5):
            self.clock.advance(1.0)
            self._feed_baseline_probes(engine)
            engine.evaluate_and_apply(trigger="periodic")
        self.assertEqual(len(self._read_decision_log()), initial_log_count)

    # ------------------------------------------------------------------
    # Scenario 4: All three dynamic degradation variants
    # ------------------------------------------------------------------
    def test_scenario4a_p1_delay_spike_moves_interactive_to_p4_only(self) -> None:
        engine, _ = self._make_engine(mode="B2")
        self._feed_baseline_probes(engine)
        engine.evaluate_and_apply(trigger="periodic")

        # Link event updates delay metadata, but delay switching waits for measured probes.
        self.clock.advance(30.0)
        resp = engine.update_link_event(
            {"link": "s1-s2", "direction": "both", "delay_ms": 20.0, "mono_ts": self.clock()}
        )
        self.assertEqual(resp["routes"]["classes"]["interactive"]["branch_id"], "P1")

        # 1st RTT violation check: hysteresis holds route on P1 (1/2).
        self._feed_baseline_probes(engine, overrides={"P1": {"p95_rtt_ms": 46.8}})
        routes_1 = engine.evaluate_and_apply(trigger="periodic")
        self.assertEqual(routes_1["classes"]["interactive"]["branch_id"], "P1")
        self.assertEqual(routes_1["classes"]["interactive"]["switch_count"], 0)

        # 2nd consecutive RTT violation: moves interactive -> P4 while bulk & sensor stay untouched!
        self.clock.advance(1.0)
        self._feed_baseline_probes(engine, overrides={"P1": {"p95_rtt_ms": 47.2}})
        routes_2 = engine.evaluate_and_apply(trigger="periodic")

        self.assertEqual(routes_2["classes"]["interactive"]["branch_id"], "P4")
        self.assertEqual(routes_2["classes"]["interactive"]["path"], [1, 5, 6])
        self.assertEqual(routes_2["classes"]["interactive"]["status"], "ACTIVE")
        self.assertEqual(routes_2["classes"]["interactive"]["switch_count"], 1)
        # Critical check: Priority 2 kept sensor on P3 and bulk on P2.
        self.assertEqual(routes_2["classes"]["bulk"]["branch_id"], "P2")
        self.assertEqual(routes_2["classes"]["bulk"]["switch_count"], 0)
        self.assertEqual(routes_2["classes"]["sensor"]["branch_id"], "P3")
        self.assertEqual(routes_2["classes"]["sensor"]["switch_count"], 0)

        events = self._read_decision_log()
        self.assertEqual(events[-1]["event"], "ROUTE_CHANGED")
        self.assertEqual(events[-1]["class_id"], "interactive")
        self.assertEqual(events[-1]["old_path"], [1, 2, 6])
        self.assertEqual(events[-1]["new_path"], [1, 5, 6])

    def test_scenario4b_p2_bandwidth_drop_moves_bulk_to_p4_immediately(self) -> None:
        engine, _ = self._make_engine(mode="B2")
        self._feed_baseline_probes(engine)
        engine.evaluate_and_apply(trigger="periodic")

        # Drop s1-s3 bandwidth to 10 Mbps -> 80% admission is 8.0 Mbps < 25.0 Mbps bulk demand.
        self.clock.advance(1.0)
        self._feed_baseline_probes(engine)
        result = engine.update_link_event(
            {"link": "s1-s3", "direction": "both", "bw_mbps": 10.0, "mono_ts": self.clock()}
        )
        routes = result["routes"]

        # Capacity violation switches immediately without waiting for 2-strike RTT/loss hysteresis.
        self.assertEqual(routes["classes"]["bulk"]["branch_id"], "P4")
        self.assertEqual(routes["classes"]["bulk"]["path"], [1, 5, 6])
        self.assertEqual(routes["classes"]["bulk"]["switch_count"], 1)
        self.assertEqual(routes["classes"]["interactive"]["branch_id"], "P1")
        self.assertEqual(routes["classes"]["interactive"]["switch_count"], 0)
        self.assertEqual(routes["classes"]["sensor"]["branch_id"], "P3")
        self.assertEqual(routes["classes"]["sensor"]["switch_count"], 0)

    def test_scenario4c_p3_loss_spike_moves_sensor_to_p4_only(self) -> None:
        engine, _ = self._make_engine(mode="B2")
        self._feed_baseline_probes(engine)
        engine.evaluate_and_apply(trigger="periodic")

        # 1st loss violation on P3 (5.0% > 0.2%): held by 2-strike hysteresis.
        self.clock.advance(1.0)
        self._feed_baseline_probes(engine, overrides={"P3": {"loss_pct": 5.0}})
        r1 = engine.evaluate_and_apply(trigger="periodic")
        self.assertEqual(r1["classes"]["sensor"]["branch_id"], "P3")

        # 2nd consecutive loss violation on P3: moves sensor -> P4, leaving interactive & bulk intact.
        self.clock.advance(1.0)
        self._feed_baseline_probes(engine, overrides={"P3": {"loss_pct": 5.0}})
        r2 = engine.evaluate_and_apply(trigger="periodic")
        self.assertEqual(r2["classes"]["sensor"]["branch_id"], "P4")
        self.assertEqual(r2["classes"]["sensor"]["path"], [1, 5, 6])
        self.assertEqual(r2["classes"]["sensor"]["switch_count"], 1)
        self.assertEqual(r2["classes"]["interactive"]["branch_id"], "P1")
        self.assertEqual(r2["classes"]["interactive"]["switch_count"], 0)
        self.assertEqual(r2["classes"]["bulk"]["branch_id"], "P2")
        self.assertEqual(r2["classes"]["bulk"]["switch_count"], 0)

    # ------------------------------------------------------------------
    # Scenario 5: Recovery & zero route oscillation
    # ------------------------------------------------------------------
    def test_scenario5_recovery_causes_zero_oscillation(self) -> None:
        engine, _ = self._make_engine(mode="B2")
        self._feed_baseline_probes(engine)
        engine.evaluate_and_apply(trigger="periodic")

        # t = 30 s: degrade P1 delay so interactive moves to P4.
        self.clock.advance(30.0)
        self._feed_baseline_probes(engine, overrides={"P1": {"p95_rtt_ms": 46.5}})
        engine.evaluate_and_apply(trigger="periodic")
        self.clock.advance(1.0)
        self._feed_baseline_probes(engine, overrides={"P1": {"p95_rtt_ms": 46.5}})
        after_move = engine.evaluate_and_apply(trigger="periodic")
        self.assertEqual(after_move["classes"]["interactive"]["branch_id"], "P4")
        self.assertEqual(after_move["classes"]["interactive"]["switch_count"], 1)

        # t = 60 s: restore P1 delay back to ~9.2 ms and run 30 ticks (t = 60..90 s).
        self.clock.advance(29.0)
        engine.update_link_event(
            {"link": "s1-s2", "direction": "both", "delay_ms": 2.0, "mono_ts": self.clock()}
        )
        for _ in range(30):
            self.clock.advance(1.0)
            self._feed_baseline_probes(engine)
            routes = engine.evaluate_and_apply(trigger="periodic")
            self.assertEqual(routes["classes"]["interactive"]["branch_id"], "P4")
            self.assertEqual(routes["classes"]["interactive"]["status"], "ACTIVE")

        # Zero oscillation: interactive stayed at 1 total move; bulk & sensor stayed at 0.
        self.assertEqual(routes["classes"]["interactive"]["switch_count"], 1)
        self.assertEqual(routes["classes"]["bulk"]["switch_count"], 0)
        self.assertEqual(routes["classes"]["sensor"]["switch_count"], 0)
        route_changes = [
            rec for rec in self._read_decision_log() if rec["event"] == "ROUTE_CHANGED"
        ]
        self.assertEqual(len(route_changes), 1)

    # ------------------------------------------------------------------
    # Scenario 6: Infeasible constraint -> immediate DEGRADED + recovery
    # ------------------------------------------------------------------
    def test_scenario6_infeasible_policy_immediate_degraded_and_recovery(self) -> None:
        engine, _ = self._make_engine(mode="B2")
        self._feed_baseline_probes(engine)
        engine.evaluate_and_apply(trigger="periodic")

        # Tighten interactive max_p95_rtt_ms below physical minimum (~9.2 ms).
        self.clock.advance(1.0)
        self._feed_baseline_probes(engine)
        routes = engine.update_class_policy("interactive", {"max_p95_rtt_ms": 5.0})

        inter = routes["classes"]["interactive"]
        self.assertEqual(inter["status"], "DEGRADED")
        self.assertEqual(inter["branch_id"], "P1")  # Best-effort forwarding retained (no blackhole).
        self.assertTrue(any("max_p95_rtt_ms" in item for item in inter["unmet_constraints"]))

        # Bulk and sensor remain ACTIVE and undisturbed on P2 and P3.
        self.assertEqual(routes["classes"]["bulk"]["status"], "ACTIVE")
        self.assertEqual(routes["classes"]["bulk"]["branch_id"], "P2")
        self.assertEqual(routes["classes"]["sensor"]["status"], "ACTIVE")
        self.assertEqual(routes["classes"]["sensor"]["branch_id"], "P3")

        events = self._read_decision_log()
        self.assertEqual(events[-1]["event"], "DEGRADED")
        self.assertEqual(events[-1]["class_id"], "interactive")

        # Relaxing threshold back to 30 ms recovers cleanly.
        self.clock.advance(1.0)
        self._feed_baseline_probes(engine)
        recovered = engine.update_class_policy("interactive", {"max_p95_rtt_ms": 30.0})
        self.assertEqual(recovered["classes"]["interactive"]["status"], "ACTIVE")
        self.assertEqual(recovered["classes"]["interactive"]["unmet_constraints"], [])
        self.assertEqual(self._read_decision_log()[-1]["event"], "RECOVERED")

    # ------------------------------------------------------------------
    # Comparison modes: B0, B1 (no premature lock), B2
    # ------------------------------------------------------------------
    def test_mode_b0_single_path_baseline_never_adapts(self) -> None:
        engine, bridge = self._make_engine(mode="B0")
        routes = engine.evaluate_and_apply(trigger="periodic")
        for cid in ("interactive", "bulk", "sensor"):
            self.assertEqual(routes["classes"][cid]["branch_id"], "P1")
            self.assertEqual(routes["classes"][cid]["path"], [1, 2, 6])
            self.assertEqual(routes["classes"][cid]["status"], "ACTIVE")

        # Even if P1 degrades heavily, B0 keeps all classes pinned to P1.
        for _ in range(3):
            self.clock.advance(1.0)
            self._feed_baseline_probes(engine, overrides={"P1": {"p95_rtt_ms": 80.0, "loss_pct": 5.0}})
            routes = engine.evaluate_and_apply(trigger="periodic")
        for cid in ("interactive", "bulk", "sensor"):
            self.assertEqual(routes["classes"][cid]["branch_id"], "P1")
            self.assertEqual(routes["classes"][cid]["switch_count"], 0)
        self.assertEqual(bridge.assignments, {"interactive": "P1", "bulk": "P1", "sensor": "P1"})

    def test_mode_b1_waits_for_all_probes_then_locks_permanently(self) -> None:
        engine, _ = self._make_engine(mode="B1")

        # At t = 0 with no probes: must NOT lock prematurely.
        r0 = engine.evaluate_and_apply(trigger="periodic")
        self.assertFalse(r0["b1_locked"])
        self.assertEqual(r0["classes"]["interactive"]["status"], "INITIALIZING")

        # With only 2 of 4 branches reporting probes: still must NOT lock.
        engine.update_probe_metrics(
            {"branch_id": "P1", "nodes": [1, 2, 6], "p95_rtt_ms": 9.2, "loss_pct": 0.45, "samples": 200, "mono_ts": self.clock()}
        )
        engine.update_probe_metrics(
            {"branch_id": "P2", "nodes": [1, 3, 6], "p95_rtt_ms": 49.0, "loss_pct": 0.0, "samples": 200, "mono_ts": self.clock()}
        )
        r_partial = engine.evaluate_and_apply(trigger="periodic")
        self.assertFalse(r_partial["b1_locked"])
        self.assertEqual(r_partial["classes"]["interactive"]["status"], "INITIALIZING")

        # Once all 4 branches have fresh probes: assigns P1/P2/P3 and locks.
        self._feed_baseline_probes(engine)
        r_init = engine.evaluate_and_apply(trigger="periodic")
        self.assertTrue(r_init["b1_locked"])
        self.assertEqual(r_init["classes"]["interactive"]["branch_id"], "P1")
        self.assertEqual(r_init["classes"]["bulk"]["branch_id"], "P2")
        self.assertEqual(r_init["classes"]["sensor"]["branch_id"], "P3")

        # Degrade P1 severely: B1 remains locked on P1 and reports unmet constraints without moving.
        for _ in range(4):
            self.clock.advance(1.0)
            self._feed_baseline_probes(engine, overrides={"P1": {"p95_rtt_ms": 55.0}})
            r_deg = engine.evaluate_and_apply(trigger="periodic")
        self.assertTrue(r_deg["b1_locked"])
        self.assertEqual(r_deg["classes"]["interactive"]["branch_id"], "P1")
        self.assertEqual(r_deg["classes"]["interactive"]["switch_count"], 0)
        self.assertTrue(r_deg["classes"]["interactive"]["unmet_constraints"])

    # ------------------------------------------------------------------
    # Edge cases: 100% loss null RTT, barrier guard, MilestoneControllerBridge
    # ------------------------------------------------------------------
    def test_null_rtt_on_100_pct_loss_marks_branch_infeasible_safely(self) -> None:
        engine, _ = self._make_engine(mode="B2")
        self._feed_baseline_probes(engine)
        engine.evaluate_and_apply(trigger="periodic")

        for _ in range(2):
            self.clock.advance(1.0)
            self._feed_baseline_probes(
                engine, overrides={"P1": {"p95_rtt_ms": None, "loss_pct": 100.0, "samples": 0}}
            )
            routes = engine.evaluate_and_apply(trigger="periodic")

        self.assertEqual(routes["classes"]["interactive"]["branch_id"], "P4")
        self.assertEqual(routes["classes"]["interactive"]["status"], "ACTIVE")

    def test_barrier_reentrancy_guard_blocks_overlapping_switch(self) -> None:
        engine, bridge = self._make_engine(mode="B2")
        self._feed_baseline_probes(engine)
        engine.evaluate_and_apply(trigger="periodic")

        bridge.in_flight_classes.add("interactive")
        for _ in range(3):
            self.clock.advance(1.0)
            self._feed_baseline_probes(engine, overrides={"P1": {"p95_rtt_ms": 50.0}})
            routes = engine.evaluate_and_apply(trigger="periodic")
        # Must not switch while Barrier + 1 s drain is in flight.
        self.assertEqual(routes["classes"]["interactive"]["branch_id"], "P1")

        # Once in-flight clears, switching proceeds on next checks.
        bridge.in_flight_classes.discard("interactive")
        for _ in range(2):
            self.clock.advance(1.0)
            self._feed_baseline_probes(engine, overrides={"P1": {"p95_rtt_ms": 50.0}})
            routes = engine.evaluate_and_apply(trigger="periodic")
        self.assertEqual(routes["classes"]["interactive"]["branch_id"], "P4")

    def test_milestone_controller_bridge_adapts_queue_and_snapshot(self) -> None:
        fake = FakeControllerBridge(self.scenarios_cfg, clock=self.clock)
        mock_ctrl = MockMilestoneController(fake, mode="B2")
        bridge = MilestoneControllerBridge(mock_ctrl)
        engine = RoutingPolicyEngine(
            bridge,
            policies_cfg=self.policies_cfg,
            scenarios_cfg=self.scenarios_cfg,
            decision_log_path=self.log_path,
            mode="B2",
            clock=self.clock,
        )
        self._feed_baseline_probes(engine)
        engine.evaluate_and_apply(trigger="periodic")

        self.assertEqual(
            mock_ctrl.queued_calls,
            [("interactive", "P1"), ("bulk", "P2"), ("sensor", "P3")],
        )
        self.assertTrue(bridge.is_switch_in_flight("interactive"))
        mock_ctrl._pending_paths.clear()
        self.assertFalse(bridge.is_switch_in_flight("interactive"))

    def test_single_violation_does_not_preempt_spare_path_p4(self) -> None:
        """An unconfirmed 1st violation on bulk must not occupy P4 ahead of interactive."""
        engine, _ = self._make_engine(mode="B2")
        self._feed_baseline_probes(engine)
        engine.evaluate_and_apply(trigger="periodic")

        # Tick 1: interactive gets its 1st RTT violation on P1 (held by 2-strike hysteresis).
        self.clock.advance(1.0)
        self._feed_baseline_probes(engine, overrides={"P1": {"p95_rtt_ms": 50.0}})
        r1 = engine.evaluate_and_apply(trigger="periodic")
        self.assertEqual(r1["classes"]["interactive"]["branch_id"], "P1")

        # Tick 2: interactive hits 2nd consecutive violation while bulk has only a 1st transient spike.
        # Bulk must stay in the joint plan on P2 so interactive cleanly moves onto spare path P4.
        # Both classes now report poor RTT in the same evaluation. Only interactive has crossed the consecutive-violation threshold.
        self.clock.advance(1.0)
        self._feed_baseline_probes(
            engine,
            overrides={"P1": {"p95_rtt_ms": 50.0}, "P2": {"p95_rtt_ms": 135.0}},
        )
        r2 = engine.evaluate_and_apply(trigger="periodic")
        self.assertEqual(r2["classes"]["interactive"]["branch_id"], "P4")
        self.assertEqual(r2["classes"]["bulk"]["branch_id"], "P2")
        self.assertEqual(r2["classes"]["bulk"]["switch_count"], 0)
        self.assertEqual(r2["classes"]["sensor"]["branch_id"], "P3")
        self.assertEqual(r2["classes"]["sensor"]["switch_count"], 0)

    def test_double_fault_colocates_udp_classes_on_p3_and_moves_bulk_to_p4(self) -> None:
        """When P1 and P2 degrade concurrently, interactive and sensor share P3 so bulk takes P4."""
        engine, _ = self._make_engine(mode="B2")
        self._feed_baseline_probes(engine)
        engine.evaluate_and_apply(trigger="periodic")

        # Step 1: degrade P1 delay so interactive moves P1 -> P4.
        for _ in range(2):
            self.clock.advance(1.0)
            self._feed_baseline_probes(engine, overrides={"P1": {"p95_rtt_ms": 205.0}})
            r1 = engine.evaluate_and_apply(trigger="periodic")
        self.assertEqual(r1["classes"]["interactive"]["branch_id"], "P4")
        self.assertEqual(r1["classes"]["bulk"]["branch_id"], "P2")
        self.assertEqual(r1["classes"]["sensor"]["branch_id"], "P3")

        # Step 2: drop P2 bandwidth to 2 Mbps and congest P2 probes while P1 is still degraded.
        self.clock.advance(2.0)
        self._feed_baseline_probes(
            engine,
            overrides={
                "P1": {"p95_rtt_ms": 205.0},
                "P2": {"p95_rtt_ms": 180.0, "loss_pct": 2.0},
            },
        )
        resp = engine.update_link_event(
            {"link": "s1-s3", "direction": "both", "bw_mbps": 2.0, "mono_ts": self.clock()}
        )
        routes = resp["routes"]

        # Interactive vacates P4 immediately to share P3 with sensor; bulk takes dedicated P4.
        self.assertEqual(routes["classes"]["interactive"]["branch_id"], "P3")
        self.assertEqual(routes["classes"]["interactive"]["status"], "ACTIVE")
        self.assertEqual(routes["classes"]["sensor"]["branch_id"], "P3")
        self.assertEqual(routes["classes"]["sensor"]["status"], "ACTIVE")
        self.assertEqual(routes["classes"]["sensor"]["switch_count"], 0)
        self.assertEqual(routes["classes"]["bulk"]["branch_id"], "P4")
        self.assertEqual(routes["classes"]["bulk"]["status"], "ACTIVE")
        self.assertEqual(routes["classes"]["bulk"]["switch_count"], 1)

    def test_udp_colocation_rejected_when_aggregate_demand_exceeds_admission_bw(self) -> None:
        """UDP classes must not share a branch whose admission capacity cannot carry both."""
        engine, _ = self._make_engine(mode="B2")
        self._feed_baseline_probes(engine)
        engine.evaluate_and_apply(trigger="periodic")

        # Move interactive to P4 first via P1 delay spike.
        for _ in range(2):
            self.clock.advance(1.0)
            self._feed_baseline_probes(engine, overrides={"P1": {"p95_rtt_ms": 205.0}})
            engine.evaluate_and_apply(trigger="periodic")

        # Narrow P3 to 1.3 Mbps (1.04 Mbps admission: fits interactive 1.0 or sensor 0.2 alone, NOT 1.2 combined).
        self.clock.advance(1.0)
        self._feed_baseline_probes(
            engine,
            overrides={"P1": {"p95_rtt_ms": 205.0}, "P2": {"p95_rtt_ms": 180.0, "loss_pct": 2.0}},
        )
        engine.update_link_event(
            {"link": "s1-s4", "direction": "both", "bw_mbps": 1.3, "mono_ts": self.clock()}
        )
        resp = engine.update_link_event(
            {"link": "s1-s3", "direction": "both", "bw_mbps": 2.0, "mono_ts": self.clock()}
        )
        routes = resp["routes"]

        # Because P3 cannot carry 1.2 Mbps combined and TCP bulk never shares P4 with UDP,
        # healthy interactive (P4) and sensor (P3) stay put while bulk reports DEGRADED on P2.
        self.assertEqual(routes["classes"]["interactive"]["branch_id"], "P4")
        self.assertEqual(routes["classes"]["sensor"]["branch_id"], "P3")
        self.assertEqual(routes["classes"]["bulk"]["branch_id"], "P2")
        self.assertEqual(routes["classes"]["bulk"]["status"], "DEGRADED")

    def test_bulk_tcp_never_colocates_with_udp_when_two_branches_are_up(self) -> None:
        """Even when P1, P2, and P3 all fail QoS, TCP bulk must not share P4 with UDP classes."""
        engine, _ = self._make_engine(mode="B2")
        self._feed_baseline_probes(engine)
        engine.evaluate_and_apply(trigger="periodic")

        # Degrade P1 (high RTT), P2 (low bw + high RTT), and P3 (5% loss); only P4 stays healthy.
        for _ in range(2):
            self.clock.advance(1.0)
            self._feed_baseline_probes(
                engine,
                overrides={
                    "P1": {"p95_rtt_ms": 205.0},
                    "P2": {"p95_rtt_ms": 180.0, "loss_pct": 2.0},
                    "P3": {"loss_pct": 5.0},
                },
            )
            routes = engine.evaluate_and_apply(trigger="periodic")
        resp = engine.update_link_event(
            {"link": "s1-s3", "direction": "both", "bw_mbps": 2.0, "mono_ts": self.clock()}
        )
        routes = resp["routes"]

        # UDP interactive + sensor share P4 (serving 2 feasible classes) while TCP bulk stays separate on P2.
        self.assertEqual(routes["classes"]["interactive"]["branch_id"], "P4")
        self.assertEqual(routes["classes"]["sensor"]["branch_id"], "P4")
        self.assertNotEqual(routes["classes"]["bulk"]["branch_id"], "P4")
        self.assertEqual(routes["classes"]["bulk"]["status"], "DEGRADED")


if __name__ == "__main__":
    unittest.main()
