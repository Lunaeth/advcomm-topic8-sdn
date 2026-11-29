"""Group 5 M1: discover the core and forward the h1/h4 ICMP test over P1.

From the repository root: osken-manager --observe-links controller/controller.py
"""

import json
from pathlib import Path

from os_ken.base import app_manager
from os_ken.controller import ofp_event
from os_ken.controller.handler import (
    CONFIG_DISPATCHER, DEAD_DISPATCHER, MAIN_DISPATCHER, set_ev_cls,
)
from os_ken.lib.packet import arp, ether_types, ethernet, in_proto, packet
from os_ken.ofproto import ofproto_v1_3
from os_ken.topology import event


CONFIG_DIR = Path(__file__).resolve().parents[1] / "config"
ARP_COOKIE = 0x10
PING_COOKIE = 0x11


class MilestoneController(app_manager.OSKenApp):
    OFP_VERSIONS = [ofproto_v1_3.OFP_VERSION]

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        with (CONFIG_DIR / "scenarios.json").open(encoding="utf-8") as source:
            network = json.load(source)
        with (CONFIG_DIR / "policies.json").open(encoding="utf-8") as source:
            self.path = json.load(source)["probe_branches"]["P1"]["nodes"]

        dpids = {sw["name"]: int(sw["dpid"], 16) for sw in network["switches"]}
        self.switch_ids = set(dpids.values())
        self.hosts = {host["name"]: host for host in network["hosts"]}
        self.host_by_ip = {}
        self.host_by_port = {}
        for host in self.hosts.values():
            ip = host["ip"].split("/")[0]
            self.host_by_ip[ip] = host
            self.host_by_port[dpids[host["switch"]], host["switch_port"]] = ip

        self.datapaths = {}
        # Each directed LLDP observation records local and peer port numbers.
        self.links = {}
        self.installed = {}

    @staticmethod
    def add_output(dp, cookie, priority, match, output):
        parser = dp.ofproto_parser
        apply = parser.OFPInstructionActions(dp.ofproto.OFPIT_APPLY_ACTIONS, [output])
        dp.send_msg(parser.OFPFlowMod(
            datapath=dp, cookie=cookie, priority=priority, match=match,
            instructions=[apply],
        ))

    @staticmethod
    def clear_ping(dp):
        ofp = dp.ofproto
        dp.send_msg(dp.ofproto_parser.OFPFlowMod(
            datapath=dp, table_id=0, cookie=PING_COOKIE, cookie_mask=0xffffffffffffffff,
            command=ofp.OFPFC_DELETE, out_port=ofp.OFPP_ANY, out_group=ofp.OFPG_ANY,
            match=dp.ofproto_parser.OFPMatch(),
        ))

    @set_ev_cls(ofp_event.EventOFPSwitchFeatures, CONFIG_DISPATCHER)
    def switch_features(self, ev):
        dp = ev.msg.datapath
        dpid = ev.msg.datapath_id
        if dpid not in self.switch_ids:
            self.logger.warning("Ignoring unconfigured datapath %s", dpid)
            return

        parser, ofp = dp.ofproto_parser, dp.ofproto
        self.datapaths[dpid] = dp
        self.installed.pop(dpid, None)
        # OVS can retain our previous session's test rules across a reconnect.
        self.clear_ping(dp)
        controller = parser.OFPActionOutput(ofp.OFPP_CONTROLLER, ofp.OFPCML_NO_BUFFER)
        self.add_output(dp, 0, 0, parser.OFPMatch(), controller)
        self.add_output(dp, ARP_COOKIE, 100,
                        parser.OFPMatch(eth_type=ether_types.ETH_TYPE_ARP), controller)
        self.logger.info("OpenFlow 1.3 connected s%s (%s/%s); table-miss and ARP requested",
                         dpid, len(self.datapaths), len(self.switch_ids))
        self.update_ping_path()

    @set_ev_cls(ofp_event.EventOFPStateChange, DEAD_DISPATCHER)
    def switch_left(self, ev):
        dp = ev.datapath
        if self.datapaths.get(dp.id) is not dp:
            return
        del self.datapaths[dp.id]
        self.installed.pop(dp.id, None)
        self.links = {edge: ports for edge, ports in self.links.items() if dp.id not in edge}
        self.logger.info("Disconnected s%s", dp.id)
        self.update_ping_path()

    @set_ev_cls(event.EventLinkAdd)
    def link_added(self, ev):
        src, dst = ev.link.src, ev.link.dst
        self.links[src.dpid, dst.dpid] = (src.port_no, dst.port_no)
        self.logger.info("LLDP s%s:%s -> s%s:%s", src.dpid, src.port_no, dst.dpid, dst.port_no)
        self.update_ping_path()

    @set_ev_cls(event.EventLinkDelete)
    def link_removed(self, ev):
        src, dst = ev.link.src, ev.link.dst
        edge = (src.dpid, dst.dpid)
        if self.links.get(edge) == (src.port_no, dst.port_no):
            del self.links[edge]
            self.update_ping_path()

    def ping_ports(self):
        """Map each P1 switch to its input/output ports in the h1 to h4 direction."""
        if any(switch not in self.datapaths for switch in self.path):
            return {}
        ports = {}
        ingress = self.hosts["h1"]["switch_port"]
        for left, right in zip(self.path, self.path[1:]):
            forward = self.links.get((left, right))
            reverse = self.links.get((right, left))
            if forward is None or reverse != forward[::-1]:
                return {}
            egress, next_ingress = forward
            ports[left] = (ingress, egress)
            ingress = next_ingress
        ports[self.path[-1]] = (ingress, self.hosts["h4"]["switch_port"])
        return ports

    def update_ping_path(self):
        desired = self.ping_ports()
        if desired == self.installed:
            return
        for dpid, ports in self.installed.items():
            if dpid in self.datapaths and desired.get(dpid) != ports:
                self.clear_ping(self.datapaths[dpid])
        h1 = self.hosts["h1"]["ip"].split("/")[0]
        h4 = self.hosts["h4"]["ip"].split("/")[0]
        for dpid, (left, right) in desired.items():
            if self.installed.get(dpid) == (left, right):
                continue
            dp = self.datapaths[dpid]
            parser = dp.ofproto_parser
            for src, dst, ingress, egress in [(h1, h4, left, right), (h4, h1, right, left)]:
                match = parser.OFPMatch(
                    in_port=ingress, eth_type=ether_types.ETH_TYPE_IP,
                    ip_proto=in_proto.IPPROTO_ICMP, ipv4_src=src, ipv4_dst=dst,
                )
                self.add_output(dp, PING_COOKIE, 150, match, parser.OFPActionOutput(egress))
        self.installed = desired
        if desired:
            self.logger.info("Requested bidirectional M1 ICMP rules on P1: %s", desired)
        else:
            self.logger.info("P1 incomplete; withdrew M1 ICMP rules")

    @set_ev_cls(ofp_event.EventOFPPacketIn, MAIN_DISPATCHER)
    def proxy_arp(self, ev):
        msg = ev.msg
        dp = msg.datapath
        ingress = msg.match["in_port"]
        if self.datapaths.get(dp.id) is not dp:
            return
        expected_ip = self.host_by_port.get((dp.id, ingress))
        if expected_ip is None:
            return
        incoming = packet.Packet(msg.data)
        query = incoming.get_protocol(arp.arp)
        frame = incoming.get_protocol(ethernet.ethernet)
        if query is None or query.opcode != arp.ARP_REQUEST or query.src_ip != expected_ip:
            return
        source_mac = self.host_by_ip[expected_ip]["mac"]
        target = self.host_by_ip.get(query.dst_ip)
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
