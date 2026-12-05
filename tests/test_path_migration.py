"""Drive OpenFlow replies, errors and timeouts deterministically without a switch."""

import json
import unittest
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, patch

from controller.flow_manager import FlowManager
from controller.topology_state import TopologyState


class Datapath:
    def __init__(self, dpid):
        self.id = dpid
        self.ofproto = SimpleNamespace(OFPIT_APPLY_ACTIONS=4, OFPFC_DELETE_STRICT=4,
                                       OFPP_ANY=0xffffffff, OFPG_ANY=0xffffffff)
        self.ofproto_parser = Mock()
        self.ofproto_parser.OFPFlowMod.side_effect = lambda **kw: SimpleNamespace(**kw)
        self.ofproto_parser.OFPBarrierRequest.side_effect = lambda dp: SimpleNamespace()
        self.xid = 0
        self.sent = []

    def set_xid(self, message):
        self.xid += 1
        message.xid = self.xid

    def send_msg(self, message):
        self.sent.append(message)
        return True


class MigrationTests(unittest.TestCase):
    def setUp(self):
        self.now = 1.0
        clock = patch("controller.path_migration.monotonic", side_effect=lambda: self.now)
        clock.start()
        self.addCleanup(clock.stop)
        network = json.loads(Path("config/scenarios.json").read_text())
        policies = json.loads(Path("config/policies.json").read_text())
        self.topo = TopologyState(network)
        self.dps = {i: Datapath(i) for i in self.topo.switch_ids}
        for i in self.dps:
            self.topo.connect(i)
        for link in network["core_links"]:
            u, v = (int(link[key][1:]) for key in ("u", "v"))
            self.topo.add_link(u, link["u_port"], v, link["v_port"])
            self.topo.add_link(v, link["v_port"], u, link["u_port"])
        self.flows = FlowManager(self.topo, policies)
        self.active = {"interactive": "P1", "bulk": "P2", "sensor": "P3"}
        self.flows.reconcile(self.dps, self.active)

    def move(self):
        return self.flows.request_migration(self.dps, self.active, "interactive", "P4")

    def ack(self):
        for dp, xid in list(self.flows.migration.barriers):
            self.flows.handle_barrier(dp, xid)

    def advance(self, seconds):
        self.now += seconds
        self.flows.tick(self.dps)

    def test_barriers_drain_and_class_isolation(self):
        before = {i: len(d.sent) for i, d in self.dps.items()}
        self.assertTrue(self.move())
        self.assertFalse(self.move())
        tx = self.flows.migration
        self.assertEqual({d.id for d, _ in tx.barriers}, {1, 5, 6})
        dp, xid = next(iter(tx.barriers))
        # A reply from a replacement connection or with an unrelated transaction ID cannot release this phase.
        self.flows.handle_barrier(Datapath(dp.id), xid)
        self.flows.handle_barrier(dp, xid + 10000)
        self.assertEqual(len(tx.barriers), 3)
        self.flows.handle_barrier(dp, xid)
        self.assertEqual(tx.phase, "stage")
        self.ack()
        self.assertEqual({d.id for d, _ in tx.barriers}, {1, 6})
        self.assertEqual(tx.phase, "switch_ingress")
        # LLDP events may reconcile probes and ICMP during the transaction.
        self.flows.reconcile(self.dps, self.active)
        self.ack()
        self.assertEqual(tx.phase, "drain")
        self.advance(0.9)
        self.assertEqual(tx.phase, "drain")
        self.advance(0.2)
        self.assertEqual(tx.phase, "cleanup")
        self.assertEqual(self.active["interactive"], "P1")
        self.assertEqual({d.id for d, _ in tx.barriers}, {1, 2, 6})
        self.ack()
        self.assertEqual(tx.phase, "complete")
        self.assertEqual(self.active["interactive"], "P4")
        self.assertFalse(self.move())
        count = {e["step"]: e["count"] for e in tx.events if e["phase"] == "rule_install_sent"}
        self.assertEqual(count, {"stage": 4, "switch_ingress": 2, "cleanup": 4})
        self.assertEqual([e["step"] for e in tx.events if e["phase"] == "barrier_confirmed"],
                         ["stage", "switch_ingress", "cleanup"])
        self.assertGreaterEqual(tx.events[-1]["mono_ts"] - tx.events[0]["mono_ts"], 1.0)
        for i, dp in self.dps.items():
            for msg in dp.sent[before[i]:]:
                if hasattr(msg, "cookie"):
                    self.assertEqual(msg.cookie, 0x31)
        self.assertFalse(any(r.cookie == 0x31 for r in self.flows.installed[2]))
        self.assertEqual(sum(r.cookie == 0x31 for r in self.flows.installed[5]), 2)

    def test_partial_ingress_error_restores_old_route(self):
        self.move()
        self.ack()
        tx = self.flows.migration
        tx_barriers = dict((dp.id, (dp, xid)) for dp, xid in tx.barriers)
        self.flows.handle_barrier(*tx_barriers[1])
        self.flows.handle_error(*tx_barriers[6], "rejected")
        self.advance(0)
        self.assertEqual(tx.phase, "stage")
        self.assertTrue(tx.recovering)
        self.flows.handle_barrier(*tx_barriers[6])
        self.ack()
        self.ack()
        self.advance(1.1)
        self.ack()
        self.assertEqual(tx.phase, "failed")
        self.assertEqual(tx.events[-1]["confirmed_branch"], "P1")
        self.assertEqual(self.active["interactive"], "P1")
        self.assertFalse(any(r.cookie == 0x31 for r in self.flows.installed[5]))

    def test_missing_old_path_after_disconnect_withdraws_only_this_class(self):
        self.move()
        self.ack()
        self.dps.pop(1)
        self.topo.disconnect(1)
        self.flows.forget_switch(1)
        self.advance(0)
        self.advance(0)
        tx = self.flows.migration
        self.assertEqual(tx.phase, "isolate")
        self.ack()
        self.assertEqual(tx.phase, "failed")
        self.assertEqual(self.active, {"bulk": "P2", "sensor": "P3"})
        self.assertIsNone(tx.events[-1]["confirmed_branch"])

    def test_flowmod_error_during_stage_and_rollback_timeout(self):
        self.move()
        tx = self.flows.migration
        dp, xid = next(iter(tx.messages))
        self.flows.handle_error(dp, xid, "flowmod failed")
        self.advance(0)
        self.assertEqual(tx.phase, "stage")
        self.advance(tx.BARRIER_TIMEOUT + 0.1)
        self.advance(0)
        self.assertEqual(tx.phase, "isolate")
        self.ack()
        self.assertEqual(tx.phase, "failed")
        self.assertNotIn("interactive", self.active)

    def test_target_switch_reconnect_rejects_old_reply_and_restores_origin(self):
        self.move()
        tx = self.flows.migration
        old = self.dps[5]
        xid = next(xid for dp, xid in tx.barriers if dp is old)
        self.dps[5] = Datapath(5)
        self.flows.forget_switch(5)
        self.flows.handle_barrier(old, xid)
        self.flows.handle_barrier(self.dps[5], xid)
        self.assertEqual(len(tx.barriers), 3)
        self.advance(0)
        self.advance(0)
        self.assertTrue(tx.recovering)
        self.ack()
        self.ack()
        self.advance(1.1)
        self.ack()
        self.assertEqual(tx.phase, "failed")
        self.assertEqual(self.active["interactive"], "P1")

    def test_first_b2_assignment_is_confirmed_after_both_ingresses(self):
        self.active.clear()
        self.flows.reconcile(self.dps, self.active)
        self.move()
        self.assertNotIn("interactive", self.active)
        self.ack()
        self.assertNotIn("interactive", self.active)
        self.ack()
        self.assertEqual(self.active, {"interactive": "P4"})
        self.assertEqual(self.flows.migration.phase, "complete")
