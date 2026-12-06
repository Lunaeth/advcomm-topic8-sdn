"""Configured host attachments, observed LLDP links and OpenFlow 1.3 port statistics."""

from time import monotonic


COUNTERS = ("rx_bytes", "tx_bytes", "rx_packets", "tx_packets")
UNSUPPORTED_COUNTER = (1 << 64) - 1
FIRST_RESERVED_PORT = 0xffffff00
REQUEST_TIMEOUT_S = 5.0


class TopologyState:
    def __init__(self, network):
        dpids = {switch["name"]: int(switch["dpid"], 16) for switch in network["switches"]}
        self.switch_ids = set(dpids.values())
        self.connected = set()
        self.links = {}
        self.hosts_by_ip = {}
        self.host_by_port = {}
        for item in network["hosts"]:
            ip = item["ip"].split("/")[0]
            dpid, port = dpids[item["switch"]], item["switch_port"]
            self.hosts_by_ip[ip] = dict(ip=ip, name=item["name"], mac=item["mac"],
                                        dpid=dpid, port=port)
            self.host_by_port[dpid, port] = ip

        # Capacity comes from the configured link profile; port numbers come from LLDP.
        self._capacity = {}
        for link in network["core_links"]:
            endpoints = frozenset(((dpids[link["u"]], link["u_port"]),
                                   (dpids[link["v"]], link["v_port"])))
            self._capacity[endpoints] = link["bw_mbps"]
        self._pending = {}
        self._samples = {}

    def connect(self, dpid):
        if dpid not in self.switch_ids:
            return False
        # A new OpenFlow session must rediscover links and establish new counter baselines.
        self.disconnect(dpid)
        self.connected.add(dpid)
        return True

    def disconnect(self, dpid):
        self.connected.discard(dpid)
        self.links = {edge: ports for edge, ports in self.links.items() if dpid not in edge}
        self._pending.pop(dpid, None)
        self._samples.pop(dpid, None)

    def add_link(self, src, src_port, dst, dst_port):
        if src == dst or src not in self.connected or dst not in self.connected:
            return False
        if self.links.get((src, dst)) == (src_port, dst_port):
            return False
        # One physical port has one peer. Withdraw stale directions if cabling changes.
        endpoints = {(src, src_port), (dst, dst_port)}
        for (u, v), (up, vp) in list(self.links.items()):
            old_endpoints = {(u, up), (v, vp)}
            if endpoints != old_endpoints and endpoints.intersection(old_endpoints):
                del self.links[u, v]
        self.links[src, dst] = (src_port, dst_port)
        return True

    def remove_link(self, src, src_port, dst, dst_port):
        # A delayed deletion for the old port pair must not remove a newer observation.
        if self.links.get((src, dst)) != (src_port, dst_port):
            return False
        del self.links[src, dst]
        return True

    def path_ports(self, src_ip, dst_ip, nodes):
        """Resolve a source-to-destination switch path to (dpid, in_port, out_port)."""
        src, dst = self.hosts_by_ip.get(src_ip), self.hosts_by_ip.get(dst_ip)
        if not src or not dst or src_ip == dst_ip:
            return []
        if not isinstance(nodes, (list, tuple)) or not nodes:
            return []
        if nodes[0] != src["dpid"] or nodes[-1] != dst["dpid"]:
            return []
        if not all(isinstance(node, int) and node in self.connected for node in nodes):
            return []
        if len(set(nodes)) != len(nodes):
            return []
        hops = []
        ingress = src["port"]
        for left, right in zip(nodes, nodes[1:]):
            ports = self.links.get((left, right))
            # Both directions must describe the same cable before we install a return path.
            if ports is None or self.links.get((right, left)) != ports[::-1]:
                return []
            hops.append((left, ingress, ports[0]))
            ingress = ports[1]
        hops.append((nodes[-1], ingress, dst["port"]))
        return hops

    def start_stats_request(self, dpid, xid, now=None):
        """Track a single outstanding request per connected switch, retrying after timeout."""
        now = monotonic() if now is None else now
        if dpid not in self.connected:
            return False
        pending = self._pending.get(dpid)
        if pending and now - pending["sent"] < REQUEST_TIMEOUT_S:
            return False
        self._pending[dpid] = dict(xid=xid, sent=now, ports={})
        return True

    def receive_stats(self, dpid, xid, body, more, now=None):
        """Publish only a complete reply with the current xid; return True on publication."""
        now = monotonic() if now is None else now
        pending = self._pending.get(dpid)
        if not pending or pending["xid"] != xid:
            return False
        if now - pending["sent"] >= REQUEST_TIMEOUT_S:
            del self._pending[dpid]
            return False
        for stat in body:
            if 0 < stat.port_no < FIRST_RESERVED_PORT:
                pending["ports"][stat.port_no] = stat
        # A multipart reply is one sample. Publishing its first fragment would make missing ports look disconnected.
        if more:
            return False
        previous = self._samples.get(dpid, {})
        self._samples[dpid] = {
            port: self._port_sample(dpid, stat, previous.get(port), now)
            for port, stat in pending["ports"].items()
        }
        del self._pending[dpid]
        return True

    @staticmethod
    def _port_sample(dpid, stat, previous, now):
        duration_ns = None
        if stat.duration_sec != 0xffffffff and 0 <= stat.duration_nsec < 1_000_000_000:
            duration_ns = stat.duration_sec * 1_000_000_000 + stat.duration_nsec
        row = dict(dpid=dpid, port=stat.port_no, mono_ts=now, duration_ns=duration_ns)
        for field in COUNTERS:
            value = getattr(stat, field)
            row[field] = None if value == UNSUPPORTED_COUNTER else value

        interval = None
        if previous and now > previous["mono_ts"]:
            interval = now - previous["mono_ts"]
            if duration_ns is not None and previous["duration_ns"] is not None:
                elapsed_ns = duration_ns - previous["duration_ns"]
                if elapsed_ns > 0:
                    interval = elapsed_ns / 1_000_000_000
                elif elapsed_ns < 0:
                    interval = None  # The port was recreated.
            # A falling cumulative counter breaks the rate baseline. Keep this sample as the start of the next interval.
            if any(row[f] is not None and previous[f] is not None and row[f] < previous[f]
                   for f in COUNTERS):
                interval = None
        row["interval_s"] = interval
        for field in COUNTERS:
            delta = None
            if interval is not None and row[field] is not None and previous[field] is not None:
                delta = row[field] - previous[field]
            row["delta_" + field] = delta
        for direction in ("rx", "tx"):
            byte_delta = row["delta_" + direction + "_bytes"]
            packet_delta = row["delta_" + direction + "_packets"]
            row[direction + "_mbps"] = (byte_delta * 8 / interval / 1e6
                                         if byte_delta is not None else None)
            row[direction + "_pps"] = packet_delta / interval if packet_delta is not None else None
        return row

    def snapshot(self):
        """Return configured hosts, reciprocal LLDP core links and sampled physical ports."""
        links = []
        for (u, v), (u_port, v_port) in sorted(self.links.items()):
            if u >= v or self.links.get((v, u)) != (v_port, u_port):
                continue
            endpoints = frozenset(((u, u_port), (v, v_port)))
            links.append(dict(u=u, u_port=u_port, v=v, v_port=v_port,
                              bw_mbps=self._capacity.get(endpoints)))
        counters = [self._samples[dpid][port].copy() for dpid in sorted(self._samples)
                    for port in sorted(self._samples[dpid])]
        return dict(switches=sorted(self.connected), links=links,
                    hosts=[host.copy() for host in self.hosts_by_ip.values()],
                    host_source="configured", port_counters=counters)
