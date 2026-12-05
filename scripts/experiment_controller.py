"""Connect Qingyuan's forwarding app to Andrew's live policy engine for an experiment."""

import json
import os
import time
from pathlib import Path
from urllib.parse import urlparse

from os_ken.base.app_manager import lookup_service_brick
from os_ken.lib import hub
from controller.controller import CONFIG_DIR, MilestoneController
from policy.policy_api import create_wsgi_app
from policy.routing_policy import MilestoneControllerBridge, RoutingPolicyEngine


class ExperimentController(MilestoneController):
    """Run the real policy and its REST service in the controller's eventlet process."""

    def __init__(self, *args, **kwargs):
        super().__init__(*args, **kwargs)
        config = json.loads((CONFIG_DIR / "policies.json").read_text())
        self.mode = os.environ.get("SDN_ROUTING_MODE", config["mode"])
        if self.assignment_source == "fixed_test_fixture":
            raise ValueError("Start the integrated experiment without the B1 forwarding fixture.")
        evidence_dir = Path(
            os.environ.get("TOPIC8_EVIDENCE", str(CONFIG_DIR.parent / "results" / "raw" / "live_demo"))
        )
        evidence_dir.mkdir(parents=True, exist_ok=True)
        self.engine = RoutingPolicyEngine(
            MilestoneControllerBridge(self), mode=self.mode,
            policies_path=CONFIG_DIR / "policies.json", scenarios_path=CONFIG_DIR / "scenarios.json",
            decision_log_path=evidence_dir / "route_decisions.jsonl",
        )
        endpoint = urlparse(config["controller_rest_url"])
        self.http = hub.WSGIServer((endpoint.hostname, endpoint.port), create_wsgi_app(self.engine))
        self.branches = set(config["probe_branches"])
        self.startup_complete = False
        self.first_probe_batch = None

    def start(self):
        super().start()
        self.threads.append(hub.spawn(self.http.serve_forever))
        self.threads.append(hub.spawn(self.run_policy))

    def ready_to_rank(self):
        """Wait for discovery and two distinct one-second observations of every branch."""
        paths = self.engine.get_topology_snapshot()["branches"]
        if not all(paths.get(b, {}).get("up") for b in self.branches):
            self.first_probe_batch = None
            return False
        # B0 uses a fixed path, so link discovery is sufficient. B1 and B2 also need comparable observations across all branches.
        if self.mode == "B0":
            return True
        if any(paths[b]["stale"] for b in self.branches):
            return False
        # The relay posts the four rows in succession using one timestamp per batch.
        stamps = {paths[b]["mono_ts"] for b in self.branches}
        if len(stamps) != 1 or None in stamps:
            return False
        stamp = stamps.pop()
        if self.first_probe_batch is None:
            self.first_probe_batch = stamp
        return stamp > self.first_probe_batch

    def run_policy(self):
        next_discovery = 0.0
        while self.is_active:
            now = time.monotonic()
            if now >= next_discovery:
                discovery = lookup_service_brick("switches")
                if discovery is not None and discovery.link_discovery:
                    # Wake the OS-Ken 3.1 scheduler; only received frames refresh link ages.
                    discovery.lldp_event.set()
                next_discovery = now + 1.0
            if not self.startup_complete:
                self.startup_complete = self.ready_to_rank()
                if not self.startup_complete:
                    hub.sleep(0.1)
                    continue
            self.engine.evaluate_and_apply()
            hub.sleep(1.0)
