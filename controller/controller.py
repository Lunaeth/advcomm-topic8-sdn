"""Group 5 OpenFlow 1.3 controller for topology, port statistics and forwarding.

Run from the repository root with osken-manager --observe-links controller/controller.py.
"""

import json
import os
import tempfile
from pathlib import Path
from time import monotonic

from os_ken.base import app_manager
from os_ken.controller import event as app_event, ofp_event
from os_ken.controller.handler import (
    CONFIG_DISPATCHER, DEAD_DISPATCHER, MAIN_DISPATCHER, set_ev_cls,
)
from os_ken.lib import hub
from os_ken.lib.packet import arp, ether_types, ethernet, packet
from os_ken.ofproto import ofproto_v1_3
from os_ken.topology import event
from os_ken.topology.api import get_link

# osken-manager also supports loading this app by its filename.
if __package__:
    from .flow_manager import FlowManager
    from .topology_state import TopologyState
else:
    from flow_manager import FlowManager
    from topology_state import TopologyState


CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"
ARP_COOKIE = 0x10
POLL_SECONDS = 1.0


class _MaintenanceTick(app_event.EventBase):
    pass


class _ClassPathRequest(app_event.EventBase):
    def __init__(self, class_id, branch):
        super().__init__()
        self.class_id = class_id
        self.branch = branch


class MilestoneController(app_manager.OSKenApp):
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        with (CONFIG_DIR / "scenarios.json").open(encoding="utf-8") as source:
            self.topology = TopologyState(json.load(source))
        with (CONFIG_DIR / "policies.json").open(encoding="utf-8") as source:
            policies = json.load(source)

        self.datapaths = {}
        self.flows = FlowManager(self.topology, policies)
        baseline = os.environ.get("ACN_FIXED_BASELINE")
        if baseline is not None and baseline not in ("B0", "B1"):
            raise ValueError("ACN_FIXED_BASELINE accepts B0 or B1")
        self.mode = baseline or policies["mode"]
        if self.mode not in ("B0", "B1", "B2"):
            raise ValueError(f"Unknown routing mode {self.mode!r}")
        self.assignments = {}
        self.assignment_source = "awaiting_policy"
        if self.mode == "B0":
            self.assignments = {cls["class_id"]: "P1" for cls in policies["classes"]}
            self.assignment_source = "single_path_baseline"
        elif baseline == "B1":
            # This opt-in forwarding fixture feeds the expected baseline decision.
            # A normal B1 run waits for the policy's first ranking, as B2 does.
            self.assignments = {"interactive": "P1", "bulk": "P2", "sensor": "P3"}
            self.assignment_source = "fixed_test_fixture"
        destination = os.environ.get("ACN_TOPOLOGY_SNAPSHOT")
        self.snapshot_file = Path(destination) if destination else None
        self._pending_paths = {}
        self._next_poll = 0.0
        self._tick_pending = False
        self.logger.info("Routing mode %s; initial application assignments %s", self.mode, self.assignments)

    def start(self):
        super().start()
        self.threads.append(hub.spawn(self._timer))

    def _timer(self):
        while self.is_active:
            # Coalesce timer ticks so a slow switch cannot build up a backlog of maintenance events.
            if not self._tick_pending:
                self._tick_pending = True
                self.send_event(self.name, _MaintenanceTick())
            hub.sleep(0.1)

    @set_ev_cls(_MaintenanceTick)
    def maintain(self, ev):
        # Timer, topology, decision and barrier events all run on this app's event loop.
        self._tick_pending = False
        self.flows.tick(self.datapaths)
        self._apply_next_path()
        now = monotonic()
        if now < self._next_poll:
            return
        self._next_poll = now + POLL_SECONDS
        for dpid, dp in self.datapaths.items():
            if dp.state != MAIN_DISPATCHER:
                continue
            req = dp.ofproto_parser.OFPPortStatsRequest(dp, 0, dp.ofproto.OFPP_ANY)
            dp.set_xid(req)
            if self.topology.start_stats_request(dpid, req.xid):
                dp.send_msg(req)
        if self.snapshot_file is not None:
            self._export_snapshot()

    def queue_class_path(self, class_id, branch):
        """Queue one preselected path. A queued decision is not an OpenFlow acknowledgement."""
        if class_id not in self.flows.classes or branch not in self.flows.branches:
            raise ValueError(f"Unknown class or branch: {class_id} -> {branch}")
        if self.mode == "B0" or self.assignment_source == "fixed_test_fixture":
            raise ValueError("The selected reference baseline has fixed assignments")
        self.send_event(self.name, _ClassPathRequest(class_id, branch))

    @set_ev_cls(_ClassPathRequest)
    def path_requested(self, ev):
        # Retain the latest requested branch per class while another change drains.
        self._pending_paths[ev.class_id] = ev.branch
        self.assignment_source = "policy_input"
        self._apply_next_path()

    def _apply_next_path(self):
        # Allow one migration at a time. Its barrier replies and drain timer must finish before the next class starts.
        if not self._pending_paths or (self.flows.migration and not self.flows.migration.finished):
            return
        for class_id, branch in list(self._pending_paths.items()):
            current = self.assignments.get(class_id)
            if self.mode == "B1" and current is not None and current != branch:
                self.logger.warning("B1 keeps %s on its first assigned branch %s", class_id, current)
                del self._pending_paths[class_id]
                continue
            # A pending request survives incomplete LLDP discovery and can be retried on a later tick.
            if not self.flows.class_plan(class_id, branch, self.datapaths):
                continue
            del self._pending_paths[class_id]
            if self.flows.request_migration(self.datapaths, self.assignments, class_id, branch):
                return

    @set_ev_cls(ofp_event.EventOFPBarrierReply, MAIN_DISPATCHER)
    def barrier_reply(self, ev):
        msg = ev.msg
        self.flows.handle_barrier(msg.datapath, msg.xid)

    @set_ev_cls(ofp_event.EventOFPErrorMsg, [CONFIG_DISPATCHER, MAIN_DISPATCHER])
    def switch_error(self, ev):
        msg = ev.msg
        detail = f"OpenFlow error type={msg.type} code={msg.code}"
        self.logger.error("%s on datapath %s xid=%s", detail, msg.datapath.id, msg.xid)
        self.flows.handle_error(msg.datapath, msg.xid, detail)

    def _export_snapshot(self):
        # A separate process can read the snapshot while the controller is polling.
        destination = self.snapshot_file
        data = self.topology.snapshot()
        data.update(mono_ts=monotonic(), mode=self.mode, assignment_source=self.assignment_source,
                    assignments=dict(self.assignments), pending=dict(self._pending_paths),
                    migration=self.flows.migration_status())
        temporary = None
        try:
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=destination.parent,
                                             prefix=destination.name + ".", delete=False) as out:
                temporary = Path(out.name)
                json.dump(data, out, allow_nan=False)
                out.write("\n")
            temporary.replace(destination)
        except OSError as error:
            self.logger.error("Disabling snapshot output to %s: %s", destination, error)
            self.snapshot_file = None
        finally:
            if temporary is not None:
                temporary.unlink(missing_ok=True)

    @set_ev_cls(ofp_event.EventOFPPortStatsReply, MAIN_DISPATCHER)
    def port_stats(self, ev):
        msg = ev.msg
        dp = msg.datapath
        if self.datapaths.get(dp.id) is dp:
            more = bool(msg.flags & dp.ofproto.OFPMPF_REPLY_MORE)
            self.topology.receive_stats(dp.id, msg.xid, msg.body, more)

    @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def switch_features(self, ev):
        dp = ev.msg.datapath
        dpid = ev.msg.datapath_id
        if not self.topology.connect(dpid):
            self.logger.warning("Ignoring unconfigured datapath %s", dpid)
            return
        self.datapaths[dpid] = dp
        self.flows.forget_switch(dpid)
        self.flows.reset_switch(dp)

        parser, ofp = dp.ofproto_parser, dp.ofproto
        controller = parser.OFPActionOutput(ofp.OFPP_CONTROLLER, ofp.OFPCML_NO_BUFFER)
        apply = parser.OFPInstructionActions(ofp.OFPIT_APPLY_ACTIONS, [controller])
        for cookie, priority, match in (
            (0, 0, parser.OFPMatch()),
            (ARP_COOKIE, 100, parser.OFPMatch(eth_type=ether_types.ETH_TYPE_ARP)),
        ):
            dp.send_msg(parser.OFPFlowMod(datapath=dp, cookie=cookie, priority=priority,
                                         match=match, instructions=[apply]))
        self.logger.info("OpenFlow 1.3 connected s%s (%s/%s); table-miss and ARP requested",
                         dpid, len(self.datapaths), len(self.topology.switch_ids))
        self.flows.reconcile(self.datapaths, self.assignments)

    @set_ev_cls(ofp_event.EventOFPStateChange, DEAD_DISPATCHER)
    def switch_left(self, ev):
        dp = ev.datapath
        if self.datapaths.get(dp.id) is not dp:
            return
        del self.datapaths[dp.id]
        self.flows.forget_switch(dp.id)
        self.topology.disconnect(dp.id)
        self.flows.reconcile(self.datapaths, self.assignments)

    @set_ev_cls(event.EventSwitchReconnected)
    def switch_reconnected(self, ev):
        # OS-Ken can preserve LLDP observations across an overlapping reconnect.
        dp = ev.switch.dp
        if self.datapaths.get(dp.id) is dp:
            for link in get_link(self):
                if dp.id in (link.src.dpid, link.dst.dpid):
                    self._add_link(link)
            self.flows.reconcile(self.datapaths, self.assignments)

    def _add_link(self, link):
        src, dst = link.src, link.dst
        changed = self.topology.add_link(src.dpid, src.port_no, dst.dpid, dst.port_no)
        if changed:
            self.logger.info("LLDP s%s:%s -> s%s:%s", src.dpid, src.port_no, dst.dpid, dst.port_no)
        return changed

    @set_ev_cls(event.EventLinkAdd)
    def link_added(self, ev):
        if self._add_link(ev.link):
            self.flows.reconcile(self.datapaths, self.assignments)

    @set_ev_cls(event.EventLinkDelete)
    def link_removed(self, ev):
        src, dst = ev.link.src, ev.link.dst
        if self.topology.remove_link(src.dpid, src.port_no, dst.dpid, dst.port_no):
            self.flows.reconcile(self.datapaths, self.assignments)

    @set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def proxy_arp(self, ev):
        """Answer on the sender's configured access port so ARP stays off the core mesh."""
        msg = ev.msg
        dp = msg.datapath
        ingress = msg.match["in_port"]
        if self.datapaths.get(dp.id) is not dp:
            return
        expected_ip = self.topology.host_by_port.get((dp.id, ingress))
        if expected_ip is None:
            return
        incoming = packet.Packet(msg.data)
        query = incoming.get_protocol(arp.arp)
        frame = incoming.get_protocol(ethernet.ethernet)
        if query is None or query.opcode != arp.ARP_REQUEST or query.src_ip != expected_ip:
            return
        source_mac = self.topology.hosts_by_ip[expected_ip]["mac"]
        target = self.topology.hosts_by_ip.get(query.dst_ip)
        if frame is None or frame.src != source_mac or query.src_mac != source_mac or target is None:
            return

        reply = packet.Packet()
        reply.add_protocol(ethernet.ethernet(
            dst=source_mac, src=target["mac"], ethertype=ether_types.ETH_TYPE_ARP,
        ))
        reply.add_protocol(arp.arp(
            opcode=arp.ARP_REPLY, src_mac=target["mac"], src_ip=query.dst_ip,
            dst_mac=source_mac, dst_ip=expected_ip,
        ))
        reply.serialize()
        parser, ofp = dp.ofproto_parser, dp.ofproto
        dp.send_msg(parser.OFPPacketOut(
            datapath=dp, buffer_id=ofp.OFP_NO_BUFFER, in_port=ofp.OFPP_CONTROLLER,
            actions=[parser.OFPActionOutput(ingress)], data=reply.data,
        ))
        self.logger.debug("Proxy ARP %s for %s at s%s:%s",
                          query.dst_ip, expected_ip, dp.id, ingress)
