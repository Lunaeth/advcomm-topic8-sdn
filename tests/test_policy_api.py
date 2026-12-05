"""HTTP API and CLI tests for policy/policy_api.py and policy/policy_client.py."""

from __future__ import annotations

import io
import json
from pathlib import Path
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from wsgiref.simple_server import WSGIRequestHandler, make_server

from policy import policy_client
from policy.policy_api import JSON_CONTENT_TYPE, PolicyAPIService, create_wsgi_app
from policy.routing_policy import FakeControllerBridge, RoutingPolicyEngine


REPO_ROOT = Path(__file__).resolve().parents[1]
CONFIG_DIR = REPO_ROOT / "config"


class _QuietHandler(WSGIRequestHandler):
    def log_message(self, format: str, *args) -> None:  # noqa: A002
        return


class PolicyAPITest(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp_dir = tempfile.TemporaryDirectory()
        self.log_path = Path(self.tmp_dir.name) / "route_decisions.jsonl"
        with (CONFIG_DIR / "policies.json").open("r", encoding="utf-8") as fh:
            self.policies_cfg = json.load(fh)
        with (CONFIG_DIR / "scenarios.json").open("r", encoding="utf-8") as fh:
            self.scenarios_cfg = json.load(fh)

        # The HTTP requests use real sockets; the injected clock makes probe ages and hold-down timing reproducible.
        self.now = 2000.0
        self.bridge = FakeControllerBridge(self.scenarios_cfg, clock=self._clock)
        self.engine = RoutingPolicyEngine(
            self.bridge,
            policies_cfg=self.policies_cfg,
            scenarios_cfg=self.scenarios_cfg,
            decision_log_path=self.log_path,
            mode="B2",
            clock=self._clock,
        )
        self.service = PolicyAPIService(self.engine)

        # Spin up a real local WSGI HTTP server on an ephemeral port.
        self.httpd = make_server(
            "127.0.0.1",
            0,
            create_wsgi_app(self.engine),
            handler_class=_QuietHandler,
        )
        self.port = self.httpd.server_port
        self.base_url = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.thread.join(timeout=2.0)
        self.tmp_dir.cleanup()

    def _clock(self) -> float:
        return self.now

    def _http(
        self,
        method: str,
        path: str,
        raw_body: bytes | None = None,
    ) -> tuple[int, str, dict]:
        req = urllib.request.Request(
            self.base_url + path,
            data=raw_body,
            headers={"Content-Type": "application/json"} if raw_body is not None else {},
            method=method,
        )
        try:
            with urllib.request.urlopen(req, timeout=3.0) as resp:
                return (
                    resp.status,
                    resp.headers.get("Content-Type", ""),
                    json.loads(resp.read().decode("utf-8")),
                )
        except urllib.error.HTTPError as exc:
            try:
                body = json.loads(exc.read().decode("utf-8"))
                return (
                    exc.code,
                    exc.headers.get("Content-Type", ""),
                    body,
                )
            finally:
                exc.close()

    def _post_baseline_probes(self) -> None:
        samples = [
            {"branch_id": "P1", "nodes": [1, 2, 6], "p95_rtt_ms": 9.4, "loss_pct": 0.45, "samples": 200, "mono_ts": self.now},
            {"branch_id": "P2", "nodes": [1, 3, 6], "p95_rtt_ms": 49.0, "loss_pct": 0.0, "samples": 200, "mono_ts": self.now},
            {"branch_id": "P3", "nodes": [1, 4, 6], "p95_rtt_ms": 13.0, "loss_pct": 0.0, "samples": 200, "mono_ts": self.now},
            {"branch_id": "P4", "nodes": [1, 5, 6], "p95_rtt_ms": 21.5, "loss_pct": 0.0, "samples": 200, "mono_ts": self.now},
        ]
        for payload in samples:
            status, ctype, body = self._http(
                "POST", "/probe-metrics", json.dumps(payload).encode("utf-8")
            )
            self.assertEqual(status, 200)
            self.assertEqual(ctype, JSON_CONTENT_TYPE)
            self.assertTrue(body["accepted"])

    def test_all_endpoints_return_utf8_json_and_expected_schemas(self) -> None:
        self._post_baseline_probes()
        self.engine.evaluate_and_apply(trigger="periodic")

        # GET /topology
        status, ctype, topo = self._http("GET", "/topology")
        self.assertEqual(status, 200)
        self.assertEqual(ctype, JSON_CONTENT_TYPE)
        self.assertEqual(topo["switches"], [1, 2, 3, 4, 5, 6])
        self.assertEqual(len(topo["hosts"]), 6)
        self.assertEqual(len(topo["links"]), 8)
        self.assertIn("P1", topo["branches"])
        self.assertFalse(topo["branches"]["P1"]["stale"])

        # GET /routes
        status, ctype, routes = self._http("GET", "/routes")
        self.assertEqual(status, 200)
        self.assertEqual(ctype, JSON_CONTENT_TYPE)
        self.assertEqual(routes["mode"], "B2")
        self.assertEqual(routes["classes"]["interactive"]["branch_id"], "P1")
        self.assertEqual(routes["classes"]["bulk"]["branch_id"], "P2")
        self.assertEqual(routes["classes"]["sensor"]["branch_id"], "P3")

    def test_put_policy_scenario6_and_error_codes(self) -> None:
        self._post_baseline_probes()
        self.engine.evaluate_and_apply(trigger="periodic")

        # Scenario 6: PUT /policies/interactive {"max_p95_rtt_ms": 5.0} -> immediate DEGRADED.
        status, ctype, body = self._http(
            "PUT", "/policies/interactive", json.dumps({"max_p95_rtt_ms": 5.0}).encode("utf-8")
        )
        self.assertEqual(status, 200)
        self.assertEqual(ctype, JSON_CONTENT_TYPE)
        self.assertEqual(body["classes"]["interactive"]["status"], "DEGRADED")
        self.assertEqual(body["classes"]["bulk"]["branch_id"], "P2")
        self.assertEqual(body["classes"]["sensor"]["branch_id"], "P3")

        # Malformed JSON -> HTTP 400 with application/json; charset=utf-8.
        status, ctype, err = self._http("PUT", "/policies/interactive", b"{bad-json")
        self.assertEqual(status, 400)
        self.assertEqual(ctype, JSON_CONTENT_TYPE)
        self.assertIn("error", err)

        # Immutable field rejected -> HTTP 400.
        status, ctype, err = self._http(
            "PUT", "/policies/interactive", json.dumps({"dst_port": 9999}).encode("utf-8")
        )
        self.assertEqual(status, 400)
        self.assertEqual(ctype, JSON_CONTENT_TYPE)
        self.assertIn("immutable", err["error"].lower())

        # Unknown class -> HTTP 404.
        status, ctype, err = self._http(
            "PUT", "/policies/video", json.dumps({"max_p95_rtt_ms": 20.0}).encode("utf-8")
        )
        self.assertEqual(status, 404)
        self.assertEqual(ctype, JSON_CONTENT_TYPE)
        self.assertIn("error", err)

    def test_post_link_events_and_probe_metrics_validation(self) -> None:
        self._post_baseline_probes()
        self.engine.evaluate_and_apply(trigger="periodic")

        # Valid reversed link name ("s3-s1" normalized to "s1-s3") triggers bulk -> P4.
        status, ctype, resp = self._http(
            "POST",
            "/link-events",
            json.dumps({"link": "s3-s1", "bw_mbps": 10.0, "mono_ts": self.now}).encode("utf-8"),
        )
        self.assertEqual(status, 200)
        self.assertEqual(ctype, JSON_CONTENT_TYPE)
        self.assertEqual(resp["link"], "s1-s3")
        self.assertEqual(resp["routes"]["classes"]["bulk"]["branch_id"], "P4")

        # Forbidden backup_path in /link-events -> HTTP 400.
        status, ctype, err = self._http(
            "POST",
            "/link-events",
            json.dumps({"link": "s1-s2", "delay_ms": 20.0, "backup_path": "P4"}).encode("utf-8"),
        )
        self.assertEqual(status, 400)
        self.assertEqual(ctype, JSON_CONTENT_TYPE)
        self.assertIn("error", err)

        # 100% loss probe with p95_rtt_ms: null -> HTTP 200 accepted.
        status, ctype, resp = self._http(
            "POST",
            "/probe-metrics",
            json.dumps(
                {"branch_id": "P1", "nodes": [1, 2, 6], "p95_rtt_ms": None, "loss_pct": 100.0, "samples": 0, "mono_ts": self.now}
            ).encode("utf-8"),
        )
        self.assertEqual(status, 200)
        self.assertEqual(ctype, JSON_CONTENT_TYPE)
        self.assertTrue(resp["accepted"])

        # Malformed JSON on /probe-metrics -> HTTP 400.
        status, ctype, err = self._http("POST", "/probe-metrics", b"[1, 2, 3]")
        self.assertEqual(status, 400)
        self.assertEqual(ctype, JSON_CONTENT_TYPE)
        self.assertIn("error", err)

    def test_policy_client_cli_end_to_end(self) -> None:
        self._post_baseline_probes()
        self.engine.evaluate_and_apply(trigger="periodic")

        # Test `status --json`
        stdout = io.StringIO()
        orig_stdout = policy_client.sys.stdout
        try:
            policy_client.sys.stdout = stdout
            rc = policy_client.main(["--url", self.base_url, "--json", "status"])
        finally:
            policy_client.sys.stdout = orig_stdout
        self.assertEqual(rc, 0)
        parsed = json.loads(stdout.getvalue())
        self.assertEqual(parsed["classes"]["interactive"]["branch_id"], "P1")

        # Test `set interactive --max-rtt 5` (Scenario 6 live demo command)
        stdout = io.StringIO()
        try:
            policy_client.sys.stdout = stdout
            rc = policy_client.main(
                ["--url", self.base_url, "set", "interactive", "--max-rtt", "5"]
            )
        finally:
            policy_client.sys.stdout = orig_stdout
        self.assertEqual(rc, 0)
        self.assertIn("DEGRADED", stdout.getvalue())

        # Test `topology`
        stdout = io.StringIO()
        try:
            policy_client.sys.stdout = stdout
            rc = policy_client.main(["--url", self.base_url, "topology"])
        finally:
            policy_client.sys.stdout = orig_stdout
        self.assertEqual(rc, 0)
        self.assertIn("Switches (6)", stdout.getvalue())

        # Direct service dispatch check for 404 unknown route
        status, ctype, raw = self.service.dispatch("GET", "/does-not-exist")
        self.assertEqual(status, 404)
        self.assertEqual(ctype, JSON_CONTENT_TYPE)
        self.assertIn("error", json.loads(raw))


if __name__ == "__main__":
    unittest.main()
