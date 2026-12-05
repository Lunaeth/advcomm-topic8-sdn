"""Offline regression checks for Qingyuan's topology and counter state."""
import json
import unittest
from pathlib import Path
from types import SimpleNamespace

from controller.topology_state import TopologyState, UNSUPPORTED_COUNTER


ROOT = Path(__file__).resolve().parents[1]


def stat(port, duration, count):
    seconds, nsec = divmod(int(duration * 1_000_000_000), 1_000_000_000)
    return SimpleNamespace(port_no=port, duration_sec=seconds, duration_nsec=nsec,
                           rx_bytes=count, tx_bytes=count, rx_packets=count, tx_packets=count)


class TopologyTests(unittest.TestCase):
    def setUp(self):
        self.state = s = TopologyState(json.loads((ROOT / "config/scenarios.json").read_text()))
        for node in (1, 2, 6):
            s.connect(node)
        self.src, self.dst = "10.0.0.1", "10.0.0.4"

    def test_discovery_path_and_reconnect(self):
        s = self.state
        for edge in [(1,4,2,1), (2,1,1,4), (2,2,6,4)]:
            s.add_link(*edge)
        self.assertEqual(s.path_ports(self.src, self.dst, [1,2,6]), [])
        s.add_link(6,4,2,2)
        self.assertEqual(s.path_ports(self.src, self.dst, [1,2,6]), [(1,1,4),(2,1,2),(6,4,1)])
        self.assertEqual(s.path_ports(self.dst, self.src, [6,2,1]), [(6,1,4),(2,2,1),(1,4,1)])
        self.assertFalse(s.path_ports(self.src, self.dst, [1,2,1,2,6]))
        self.assertEqual(s.path_ports(self.src, "10.0.0.2", [1]), [(1,1,2)])
        self.assertEqual(len(s.snapshot()["links"]), 2)
        self.assertEqual(s.snapshot()["links"][0]["bw_mbps"], 20)
        s.connect(2)
        self.assertEqual(s.snapshot()["links"], [])
        self.assertFalse(s.path_ports(self.src, self.dst, [1,2,6]))

    def test_port_rewire_and_late_old_delete(self):
        s = self.state
        s.add_link(1,4,2,1)
        s.add_link(2,1,1,4)
        s.add_link(1,4,6,1)
        self.assertNotIn((2,1),s.links)
        self.assertFalse(s.remove_link(1,4,2,1))
        self.assertEqual(s.links, {(1,6):(4,1)})

    def test_multipart_then_rate_and_removed_port(self):
        s = self.state
        s.start_stats_request(1,5,7.0)
        self.assertFalse(s.receive_stats(1,5,[stat(1,10,50),stat(2,10,100)],True,7.1))
        self.assertEqual(s.snapshot()["port_counters"], [])
        self.assertFalse(s.start_stats_request(1,6,7.2))
        self.assertFalse(s.receive_stats(1,80,[],False,7.3))
        self.assertTrue(s.receive_stats(1,5,[stat(0xfffffffe,10,150)],False,7.4))
        rows = s.snapshot()["port_counters"]
        self.assertEqual([r["port"] for r in rows], [1,2])
        self.assertIsNone(rows[0]["tx_mbps"])
        # The next complete sample adds 125,000 bytes in one second of port time, which is exactly 1 Mbps.
        s.start_stats_request(1,6,8.0)
        s.receive_stats(1,6,[stat(1,11,125050)],False,8.1)
        row, = s.snapshot()["port_counters"]
        self.assertEqual(row["tx_mbps"], 1)
        self.assertEqual(row["tx_pps"], 125000)
        self.assertEqual(row["delta_tx_bytes"], 125000)
        self.assertEqual(row["mono_ts"], 8.1)

    def test_reset_timeout_reconnect_and_reserved_fields(self):
        s = self.state
        for xid, duration, value, t in [(5,10,100,7.), (6,11,15,8.), (7,1,30,9.), (8,2,50,10.)]:
            self.assertTrue(s.start_stats_request(1,xid,t))
            item = stat(1,duration,value)
            item.rx_packets = UNSUPPORTED_COUNTER
            s.receive_stats(1,xid,[item],False,t+0.2)
            row, = s.snapshot()["port_counters"]
            self.assertIsNone(row["rx_packets"])
            self.assertIsNone(row["rx_pps"])
            if xid != 8:
                self.assertIsNone(row["interval_s"])
            else:
                self.assertEqual(row["delta_tx_bytes"], 20)
        s.start_stats_request(1,9,11.0)
        self.assertTrue(s.start_stats_request(1,10,16.1))
        self.assertFalse(s.receive_stats(1,9,[],False,16.2))
        s.disconnect(1)
        self.assertEqual(s.snapshot()["port_counters"], [])
        self.assertFalse(s.start_stats_request(1,11,17.))
        s.connect(1)
        self.assertFalse(s.receive_stats(1,10,[],False,17.))
        s.start_stats_request(1,11,18.)
        self.assertFalse(s.receive_stats(1,11,[],False,24.))
        self.assertEqual(s.snapshot()["port_counters"], [])

    def test_complete_connected_topology_and_serializable_snapshot(self):
        s = self.state
        for dpid in s.switch_ids:
            s.connect(dpid)
        cfg=json.loads((ROOT/"config/scenarios.json").read_text())
        for link in cfg["core_links"]:
            u,v=int(link["u"][1:]),int(link["v"][1:])
            a,b=link["u_port"],link["v_port"]
            s.add_link(u,a,v,b)
            s.add_link(v,b,u,a)
        snapshot=json.loads(json.dumps(s.snapshot()))
        self.assertEqual(len(snapshot["switches"]),6)
        self.assertEqual(len(snapshot["links"]),8)
        self.assertEqual(len(snapshot["hosts"]),6)


if __name__ == "__main__":
    unittest.main(verbosity=2)
