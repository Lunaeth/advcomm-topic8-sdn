"""One serialized OpenFlow path transaction. Call its hooks from the app event loop."""

from collections import deque
import logging
from time import monotonic


LOG = logging.getLogger(__name__)


class PathMigration:
    BARRIER_TIMEOUT = 3.0
    DRAIN_SECONDS = 1.0

    def __init__(self, manager, datapaths, assignments, class_id, branch):
        self.manager = manager
        self.datapaths = datapaths
        self.assignments = assignments
        self.class_id = class_id
        self.old_branch = assignments.get(class_id)
        self.new_branch = branch
        item = manager.classes[class_id]
        self.cookie = int(item["cookie"], 0)
        self.hosts = manager.topology.hosts_by_ip
        self.old_rules = {
            (dpid, rule): port for dpid, installed in manager.installed.items()
            for rule, port in installed.items() if rule.cookie == self.cookie
        }
        self.new_rules = manager.class_plan(class_id, branch, datapaths)
        if not self.new_rules:
            raise ValueError(f"Branch {branch} lacks a complete, live LLDP path")
        if self.old_branch is not None:
            old_nodes = manager.branches[self.old_branch]["nodes"]
            new_nodes = manager.branches[branch]["nodes"]
            if (old_nodes[0], old_nodes[-1]) != (new_nodes[0], new_nodes[-1]):
                raise ValueError("The paths must connect the same two edge switches")
            if set(old_nodes[1:-1]).intersection(new_nodes[1:-1]):
                raise ValueError("Live migration requires disjoint transit switches")
        self.known_rules = set(self.old_rules) | set(self.new_rules)
        self.target = self.new_rules
        self.target_branch = branch
        self.recovering = False
        self.finished = False
        self.phase = "requested"
        self.events = deque(maxlen=128)
        self.failure = None
        self.deadline = 0.0
        self.connections = {}
        self.barriers = set()
        self.messages = set()
        self._record(self.phase)

    def _record(self, phase, **details):
        timestamp = monotonic()
        self.events.append(dict(phase=phase, mono_ts=timestamp, **details))
        if phase not in ("barrier_request", "barrier_reply"):
            LOG.info("class=%s from=%s to=%s phase=%s mono_ts=%.6f details=%s",
                     self.class_id, self.old_branch, self.new_branch, phase, timestamp, details)

    def status(self):
        return dict(class_id=self.class_id, old_branch=self.old_branch, new_branch=self.new_branch,
                    phase=self.phase, failure=self.failure, events=list(self.events))

    def _is_ingress(self, key):
        dpid, rule = key
        host = self.hosts[rule.src_ip]
        return (dpid, rule.in_port) == (host["dpid"], host["port"])

    def start(self):
        self._stage()

    def _stage(self):
        self.connections = {dpid: self.datapaths[dpid] for dpid, _ in self.target}
        downstream = {k: v for k, v in self.target.items() if not self._is_ingress(k)}
        self._send_phase("stage", downstream)

    def _send_phase(self, phase, commands):
        """Queue all changes before a barrier on each touched switch connection."""
        self.phase = phase
        self._record(phase, recovering=self.recovering)
        self.barriers.clear()
        self.messages.clear()
        self.deadline = monotonic() + self.BARRIER_TIMEOUT
        touched = {}
        batch = []
        for (dpid, rule), output in commands.items():
            dp = self.datapaths.get(dpid)
            if dp is None:
                # This can occur during rollback cleanup. Reconnect removes all
                # owned cookies before that datapath can resume forwarding.
                continue
            touched[dpid] = dp
            msg = rule.flow_mod(dp, output)
            dp.set_xid(msg)
            self.messages.add((dp, msg.xid))
            batch.append((dp, msg))
        for dpid, dp in touched.items():
            msg = dp.ofproto_parser.OFPBarrierRequest(dp)
            dp.set_xid(msg)
            self.barriers.add((dp, msg.xid))
            self._record("barrier_request", step=phase, dpid=dpid, xid=msg.xid)
            batch.append((dp, msg))
        if not batch:
            self._advance()
            return
        sent_mods = 0
        for dp, msg in batch:
            if dp.send_msg(msg) is False:
                self._record("rule_install_sent", step=phase, count=sent_mods, partial=True)
                self._fail(f"s{dp.id} closed while sending {phase}")
                return
            if (dp, msg.xid) in self.messages:
                sent_mods += 1
        self._record("rule_install_sent", step=phase, count=sent_mods, partial=False)

    def barrier(self, dp, xid):
        key = (dp, xid)
        if (self.finished or self.datapaths.get(dp.id) is not dp or key not in self.barriers):
            return
        self._record("barrier_reply", step=self.phase, dpid=dp.id, xid=xid)
        self.barriers.remove(key)
        if not self.barriers:
            self._record("barrier_confirmed", step=self.phase)
            self.messages.clear()
            self._advance()

    def error(self, dp, xid, detail):
        key = (dp, xid)
        if self.datapaths.get(dp.id) is dp and (key in self.messages or key in self.barriers):
            self._fail(f"s{dp.id}, xid {xid}: {detail}")

    def _target_live(self):
        if any(self.datapaths.get(dpid) is not dp for dpid, dp in self.connections.items()):
            return False
        return self.target == self.manager.class_plan(self.class_id, self.target_branch, self.datapaths)

    def _advance(self):
        if self.phase == "isolate":
            self._finish("failed", {}, None)
            return
        if not self._target_live():
            self._fail("Target path or switch connection changed")
            return
        # The new transit rules are ready. Flip the ingress rules at both ends so replies follow the new path too.
        if self.phase == "stage":
            ingress = {k: v for k, v in self.target.items() if self._is_ingress(k)}
            self._send_phase("switch_ingress", ingress)
        elif self.phase == "switch_ingress":
            stale = self.known_rules - self.target.keys()
            if not stale:
                self._finish("failed" if self.recovering else "complete", self.target, self.target_branch)
                return
            # Keep the old rules during the drain interval so packets already on that path can finish.
            self.phase = "drain"
            self._record("drain", recovering=self.recovering)
            self.deadline = monotonic() + self.DRAIN_SECONDS
        elif self.phase == "cleanup":
            self._finish("failed" if self.recovering else "complete", self.target, self.target_branch)

    def _finish(self, phase, confirmed, branch):
        # Commit bookkeeping only after every required barrier reply. A failed
        # migration can leave a confirmed old route, or a withdrawn class.
        for rules in self.manager.installed.values():
            for rule in [key for key in rules if key.cookie == self.cookie]:
                del rules[rule]
        for (dpid, rule), port in confirmed.items():
            self.manager.installed.setdefault(dpid, {})[rule] = port
        for assignments in (self.assignments, self.manager.bound_assignments):
            if branch is None:
                assignments.pop(self.class_id, None)
            else:
                assignments[self.class_id] = branch
        self.barriers.clear()
        self.messages.clear()
        self.phase = phase
        self.finished = True
        self._record(phase, confirmed_branch=branch, recovering=self.recovering)

    def _fail(self, reason):
        # A lost barrier is an unknown outcome: both branches may still be
        # carrying packets. Never delete either before restoring both ingresses.
        self._record("error", step=self.phase, detail=reason)
        self.failure = self.failure or reason
        self.barriers.clear()
        self.messages.clear()
        prior_phase = self.phase
        self.phase = "wait_isolate" if self.recovering else "wait_restore"
        self.recovering = True
        self.deadline = monotonic() + (1.0 if prior_phase == "isolate" else 0)

    def tick(self):
        if self.finished:
            return
        now = monotonic()
        if self.phase == "wait_restore" and now >= self.deadline:
            old = (self.manager.class_plan(self.class_id, self.old_branch, self.datapaths)
                   if self.old_branch is not None else {})
            if old:
                self.target = old
                self.target_branch = self.old_branch
                self.known_rules.update(old)
                self._stage()
                return
            self.phase = "wait_isolate"
        if self.phase == "wait_isolate" and now >= self.deadline:
            # The old route is unavailable, or restoration itself failed.
            # Withdraw only this class on all reachable old/new switches.
            self._send_phase("isolate", {key: None for key in self.known_rules})
            return
        if self.phase.startswith("wait_"):
            return
        if self.phase != "isolate" and not self._target_live():
            self._fail("Target path or switch connection changed")
        elif self.phase == "drain" and now >= self.deadline:
            self._send_phase("cleanup", {key: None for key in self.known_rules - self.target.keys()})
        elif self.barriers and now >= self.deadline:
            self._fail(f"Timed out waiting for {self.phase} barrier")
