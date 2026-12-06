"""OpenFlow rules and class-scoped path updates for the Group 5 topology."""

from dataclasses import dataclass
from itertools import combinations

from os_ken.lib.packet import ether_types, in_proto

if __package__:
    from .path_migration import PathMigration
else:
    from path_migration import PathMigration

FULL_COOKIE_MASK = (1 << 64) - 1
M1_PING_COOKIE = 0x11
OTHER_PING_COOKIE = 0x12


@dataclass(frozen=True)
class Rule:
    cookie: int
    priority: int
    in_port: int
    src_ip: str
    dst_ip: str
    protocol: int
    port_field: str
    service_port: int

    def match(self, parser):
        """Bind a service to this hop while allowing the client to choose its source port."""
        fields = dict(in_port=self.in_port, eth_type=ether_types.ETH_TYPE_IP,
                      ipv4_src=self.src_ip, ipv4_dst=self.dst_ip, ip_proto=self.protocol)
        if self.port_field:
            fields[self.port_field] = self.service_port
        return parser.OFPMatch(**fields)

    def flow_mod(self, dp, output):
        parser, ofp = dp.ofproto_parser, dp.ofproto
        common = dict(datapath=dp, table_id=0, cookie=self.cookie, priority=self.priority,
                      match=self.match(parser))
        if output is None:
            return parser.OFPFlowMod(
                **common, command=ofp.OFPFC_DELETE_STRICT, cookie_mask=FULL_COOKIE_MASK,
                out_port=ofp.OFPP_ANY, out_group=ofp.OFPG_ANY,
            )
        action = parser.OFPActionOutput(output)
        apply = parser.OFPInstructionActions(ofp.OFPIT_APPLY_ACTIONS, [action])
        # ADD replaces an existing entry with the same match and priority.
        return parser.OFPFlowMod(**common, instructions=[apply])


class FlowManager:
    def __init__(self, topology, policies):
        self.topology = topology
        self.branches = policies["probe_branches"]
        self.classes = {item["class_id"]: item for item in policies["classes"]}
        interactive = self.classes["interactive"]
        self.probe_pair = (interactive["src_ip"], interactive["dst_ip"])
        self.cookies = {M1_PING_COOKIE, OTHER_PING_COOKIE}
        for item in [*self.branches.values(), *self.classes.values()]:
            self.cookies.add(int(item["cookie"], 0))
        self.bound_assignments = {}
        self.installed = {}
        self.migration = None

    def class_plan(self, class_id, branch, datapaths):
        """Return the requested rules from current reciprocal LLDP observations."""
        item = self.classes[class_id]
        src, dst = item["src_ip"], item["dst_ip"]
        hops = self._ports(src, dst, self.branches[branch]["nodes"], datapaths)
        rules = {dpid: {} for dpid, _, _ in hops}
        self._add_pair(rules, hops, src, dst, item["ip_proto"],
                       int(item["cookie"], 0), item["priority"], item["dst_port"])
        return {(dpid, rule): output for dpid, entries in rules.items()
                for rule, output in entries.items()}

    def request_migration(self, datapaths, assignments, class_id, branch):
        """Consume one policy decision in the controller event loop. Keep both dicts live."""
        if class_id not in self.classes or branch not in self.branches:
            raise ValueError(f"Unknown class or branch: {class_id} -> {branch}")
        tx = self.migration
        if tx is not None and not tx.finished:
            if (tx.class_id, tx.new_branch) == (class_id, branch):
                return False
            raise ValueError("Another path transaction is in progress")
        if assignments.get(class_id) != self.bound_assignments.get(class_id):
            raise ValueError("Assign the new branch through request_migration before changing the mapping")
        if assignments.get(class_id) == branch:
            return False
        tx = PathMigration(self, datapaths, assignments, class_id, branch)
        self.migration = tx
        tx.start()
        return True

    def handle_barrier(self, dp, xid):
        if self.migration is not None:
            self.migration.barrier(dp, xid)

    def handle_error(self, dp, xid, detail):
        if self.migration is not None:
            self.migration.error(dp, xid, detail)

    def tick(self, datapaths):
        if self.migration is not None and not self.migration.finished:
            self.migration.tick()

    def migration_status(self):
        return self.migration.status() if self.migration is not None else {"phase": "idle", "events": []}

    def forget_switch(self, dpid):
        """Discard local bookkeeping only. A new connection gets a separate reset."""
        self.installed.pop(dpid, None)

    def reset_switch(self, dp):
        """Remove this manager's retained rules from a newly connected switch."""
        self.forget_switch(dp.id)
        parser, ofp = dp.ofproto_parser, dp.ofproto
        # Match the entire cookie so reconnect cleanup leaves rules owned by other applications in place.
        for cookie in sorted(self.cookies):
            dp.send_msg(parser.OFPFlowMod(
                datapath=dp, table_id=0, cookie=cookie, cookie_mask=FULL_COOKIE_MASK,
                command=ofp.OFPFC_DELETE, out_port=ofp.OFPP_ANY, out_group=ofp.OFPG_ANY,
                match=parser.OFPMatch(),
            ))

    def _ports(self, src, dst, nodes, datapaths):
        hops = self.topology.path_ports(src, dst, nodes)
        if any(dpid not in datapaths for dpid, _, _ in hops):
            return []
        return hops

    @staticmethod
    def _add_pair(desired, hops, src, dst, protocol, cookie, priority, service_port=0):
        # Match the server port in both directions. The TCP client's ephemeral
        # port can differ between iperf3's control connection and its data stream.
        fields = {
            in_proto.IPPROTO_ICMP: ("", ""),
            in_proto.IPPROTO_TCP: ("tcp_dst", "tcp_src"),
            in_proto.IPPROTO_UDP: ("udp_dst", "udp_src"),
        }
        forward_field, reverse_field = fields[protocol]
        for dpid, ingress, egress in hops:
            forward = Rule(cookie, priority, ingress, src, dst, protocol, forward_field, service_port)
            reverse = Rule(cookie, priority, egress, dst, src, protocol, reverse_field, service_port)
            desired[dpid][forward] = egress
            desired[dpid][reverse] = ingress

    def _icmp(self, desired, datapaths):
        hosts = self.topology.hosts_by_ip
        for src, dst in combinations(sorted(hosts), 2):
            source_switch = hosts[src]["dpid"]
            dest_switch = hosts[dst]["dpid"]
            m1_pair = {src, dst} == set(self.probe_pair)
            # Use P1 for the milestone ping pair so its counters can be compared across runs.
            if source_switch == dest_switch:
                candidates = [[source_switch]]
            elif m1_pair:
                candidates = [self.branches["P1"]["nodes"]]
            else:
                candidates = [self.branches[key]["nodes"] for key in sorted(self.branches)]
            for nodes in candidates:
                if nodes[0] != source_switch:
                    nodes = nodes[::-1]
                hops = self._ports(src, dst, nodes, datapaths)
                if hops:
                    cookie = M1_PING_COOKIE if m1_pair else OTHER_PING_COOKIE
                    self._add_pair(desired, hops, src, dst, in_proto.IPPROTO_ICMP, cookie, 150)
                    break

    def reconcile(self, datapaths, assignments):
        """Install probes, diagnostic ICMP and explicitly assigned static classes.

        Omit a class to withdraw it; a later call may bind that class again.
        Changing a class with live rules requires an M3 barrier transaction.
        """
        for class_id, branch in assignments.items():
            if class_id not in self.classes or branch not in self.branches:
                raise ValueError(f"Unknown class or branch: {class_id} -> {branch}")
            if self.bound_assignments.get(class_id, branch) != branch:
                cookie = int(self.classes[class_id]["cookie"], 0)
                if any(rule.cookie == cookie for dpid in datapaths
                       for rule in self.installed.get(dpid, {})):
                    raise ValueError(f"Online route migration is unavailable for {class_id}")
        self.bound_assignments.update(assignments)

        desired = {dpid: {} for dpid in datapaths}
        self._icmp(desired, datapaths)
        src, dst = self.probe_pair
        for probe in self.branches.values():
            hops = self._ports(src, dst, probe["nodes"], datapaths)
            self._add_pair(desired, hops, src, dst, in_proto.IPPROTO_UDP,
                           int(probe["cookie"], 0), 200, probe["udp_port"])
        for class_id, branch in assignments.items():
            for (dpid, rule), output in self.class_plan(class_id, branch, datapaths).items():
                desired[dpid][rule] = output

        for dpid, current in desired.items():
            dp = datapaths[dpid]
            previous = self.installed.setdefault(dpid, {})
            # The transaction owns every rule for this class until its final
            # barrier. LLDP/reconnect events may still reconcile other traffic.
            tx = self.migration
            if tx is not None and not tx.finished:
                current = {rule: port for rule, port in current.items() if rule.cookie != tx.cookie}
                current.update((rule, port) for rule, port in previous.items() if rule.cookie == tx.cookie)
            for rule in previous.keys() - current.keys():
                dp.send_msg(rule.flow_mod(dp, None))
                del previous[rule]
            for rule, output in current.items():
                if previous.get(rule) == output:
                    continue
                dp.send_msg(rule.flow_mod(dp, output))
                previous[rule] = output
        self.bound_assignments = dict(assignments)
