"""Northbound REST API for MITS 5200G Group 5 (Topic 8).

Exposes the frozen five HTTP endpoints (plus GET /policies):
  - GET  /topology
  - GET  /routes
  - GET  /policies
  - PUT  /policies/{class_id}
  - POST /link-events
  - POST /probe-metrics

Runs inside OS-Ken's WSGIApplication on 0.0.0.0:8080 via PolicyAPIController,
and also provides a standard PEP 3333 WSGI callable (create_wsgi_app) for
framework-independent unit and integration testing.
"""

from __future__ import annotations

import json
import re
from typing import Any, Callable
from urllib.parse import unquote

from .routing_policy import RoutingPolicyEngine

try:
    from os_ken.app.wsgi import ControllerBase, Response, route
except ImportError:  # Allows offline testing on machines without os-ken/webob.
    ControllerBase = object  # type: ignore[assignment,misc]
    Response = None  # type: ignore[assignment]

    def route(_name: str, _path: str, **_kwargs: Any) -> Callable[[Any], Any]:
        def decorator(func: Any) -> Any:
            return func

        return decorator


POLICY_INSTANCE_NAME = "policy_engine"
JSON_MEDIA_TYPE = "application/json"
JSON_CONTENT_TYPE = "application/json; charset=utf-8"

_POLICY_CLASS_RE = re.compile(r"^/policies/([^/]+)$")


class PolicyAPIService:
    """Framework-agnostic HTTP dispatcher and JSON validator for the policy engine."""

    def __init__(self, engine: RoutingPolicyEngine) -> None:
        self.engine = engine

    @staticmethod
    def _json_response(status: int, payload: dict[str, Any]) -> tuple[int, str, str]:
        # Always reject NaN/Infinity so every response is strict RFC 8259 JSON.
        return status, JSON_CONTENT_TYPE, json.dumps(payload, allow_nan=False)

    @staticmethod
    def _parse_json_object(body_bytes: bytes | str | None) -> dict[str, Any]:
        # Decode UTF-8 request bytes and ensure the top-level JSON value is an object.
        if body_bytes is None:
            raise ValueError("Request body must be a valid JSON object.")
        if isinstance(body_bytes, bytes):
            try:
                raw_text = body_bytes.decode("utf-8")
            except UnicodeDecodeError as exc:
                raise ValueError("Request body must be valid UTF-8 encoded JSON.") from exc
        else:
            raw_text = body_bytes
        if not raw_text.strip():
            raise ValueError("Request body cannot be empty; expected a JSON object.")
        try:
            data = json.loads(raw_text)
        except json.JSONDecodeError as exc:
            raise ValueError(f"Malformed JSON body: {exc.msg} (pos {exc.pos}).") from exc
        if not isinstance(data, dict):
            raise ValueError("JSON request body must be an object.")
        return data

    def get_topology(self) -> tuple[int, str, str]:
        return self._json_response(200, self.engine.get_topology_snapshot())

    def get_routes(self) -> tuple[int, str, str]:
        return self._json_response(200, self.engine.get_routes_snapshot())

    def get_policies(self) -> tuple[int, str, str]:
        return self._json_response(200, self.engine.get_policies_snapshot())

    def put_policy(self, class_id: str, body_bytes: bytes | str | None) -> tuple[int, str, str]:
        try:
            payload = self._parse_json_object(body_bytes)
            result = self.engine.update_class_policy(class_id, payload)
        except KeyError as exc:
            # Unknown class_id maps to HTTP 404 Not Found.
            return self._json_response(404, {"error": exc.args[0] if exc.args else str(exc)})
        except ValueError as exc:
            # Malformed JSON, immutable fields, or out-of-range limits map to HTTP 400.
            return self._json_response(400, {"error": str(exc)})
        return self._json_response(200, result)

    def post_link_events(self, body_bytes: bytes | str | None) -> tuple[int, str, str]:
        try:
            payload = self._parse_json_object(body_bytes)
            result = self.engine.update_link_event(payload)
        except ValueError as exc:
            return self._json_response(400, {"error": str(exc)})
        return self._json_response(200, result)

    def post_probe_metrics(self, body_bytes: bytes | str | None) -> tuple[int, str, str]:
        try:
            payload = self._parse_json_object(body_bytes)
            result = self.engine.update_probe_metrics(payload)
        except ValueError as exc:
            return self._json_response(400, {"error": str(exc)})
        return self._json_response(200, result)

    def dispatch(
        self,
        method: str,
        path: str,
        body_bytes: bytes | str | None = b"",
    ) -> tuple[int, str, str]:
        """Route a raw HTTP method, path, and body to the matching handler."""
        verb = method.upper()
        clean_path = path.rstrip("/") or "/"

        # A recognized path with the wrong HTTP method returns 405; an unrecognized path falls through to 404.
        if clean_path == "/topology":
            if verb == "GET":
                return self.get_topology()
            return self._json_response(405, {"error": f"Method {verb} not allowed for /topology."})

        if clean_path == "/routes":
            if verb == "GET":
                return self.get_routes()
            return self._json_response(405, {"error": f"Method {verb} not allowed for /routes."})

        if clean_path == "/policies":
            if verb == "GET":
                return self.get_policies()
            return self._json_response(405, {"error": f"Method {verb} not allowed for /policies."})

        match = _POLICY_CLASS_RE.match(clean_path)
        if match:
            class_id = unquote(match.group(1))
            if verb == "PUT":
                return self.put_policy(class_id, body_bytes)
            return self._json_response(
                405, {"error": f"Method {verb} not allowed for /policies/{class_id}."}
            )

        if clean_path == "/link-events":
            if verb == "POST":
                return self.post_link_events(body_bytes)
            return self._json_response(
                405, {"error": f"Method {verb} not allowed for /link-events."}
            )

        if clean_path == "/probe-metrics":
            if verb == "POST":
                return self.post_probe_metrics(body_bytes)
            return self._json_response(
                405, {"error": f"Method {verb} not allowed for /probe-metrics."}
            )

        return self._json_response(404, {"error": f"Endpoint not found: {clean_path}"})


class PolicyAPIController(ControllerBase):
    """OS-Ken WSGI controller mounting the policy REST endpoints on port 8080."""

    def __init__(self, req: Any, link: Any, data: dict[str, Any], **config: Any) -> None:
        if ControllerBase is not object:
            super().__init__(req, link, data, **config)
        self.service = PolicyAPIService(data[POLICY_INSTANCE_NAME])

    @staticmethod
    def _to_webob(result: tuple[int, str, str]) -> Any:
        status, _content_type, body_text = result
        if Response is None:
            return result
        # In Python 3 WebOb, specify media type and charset separately to avoid header errors.
        return Response(
            status=status,
            content_type=JSON_MEDIA_TYPE,
            charset="utf-8",
            text=body_text,
        )

    @route("policy", "/topology", methods=["GET"])
    def get_topology(self, _req: Any, **_kwargs: Any) -> Any:
        return self._to_webob(self.service.get_topology())

    @route("policy", "/routes", methods=["GET"])
    def get_routes(self, _req: Any, **_kwargs: Any) -> Any:
        return self._to_webob(self.service.get_routes())

    @route("policy", "/policies", methods=["GET"])
    def get_policies(self, _req: Any, **_kwargs: Any) -> Any:
        return self._to_webob(self.service.get_policies())

    @route("policy", "/policies/{class_id}", methods=["PUT"])
    def put_policy(self, req: Any, class_id: str, **_kwargs: Any) -> Any:
        return self._to_webob(self.service.put_policy(class_id, req.body))

    @route("policy", "/link-events", methods=["POST"])
    def post_link_events(self, req: Any, **_kwargs: Any) -> Any:
        return self._to_webob(self.service.post_link_events(req.body))

    @route("policy", "/probe-metrics", methods=["POST"])
    def post_probe_metrics(self, req: Any, **_kwargs: Any) -> Any:
        return self._to_webob(self.service.post_probe_metrics(req.body))


def register_policy_api(wsgi_app: Any, engine: RoutingPolicyEngine) -> None:
    """Register PolicyAPIController on an OS-Ken WSGIApplication instance."""
    wsgi_app.register(PolicyAPIController, {POLICY_INSTANCE_NAME: engine})


_HTTP_STATUS_REASONS = {
    200: "200 OK",
    400: "400 Bad Request",
    404: "404 Not Found",
    405: "405 Method Not Allowed",
    500: "500 Internal Server Error",
}


def create_wsgi_app(engine: RoutingPolicyEngine) -> Callable[[dict[str, Any], Callable[..., Any]], list[bytes]]:
    """Create a standard PEP 3333 WSGI app for local HTTP tests without OS-Ken."""
    service = PolicyAPIService(engine)

    def wsgi_app(environ: dict[str, Any], start_response: Callable[..., Any]) -> list[bytes]:
        method = environ.get("REQUEST_METHOD", "GET")
        path = environ.get("PATH_INFO", "/")
        try:
            length = int(environ.get("CONTENT_LENGTH") or 0)
        except ValueError:
            length = 0
        body = environ["wsgi.input"].read(length) if length > 0 else b""
        status, content_type, body_text = service.dispatch(method, path, body)
        body_bytes = body_text.encode("utf-8")
        reason = _HTTP_STATUS_REASONS.get(status, f"{status} Error")
        start_response(
            reason,
            [
                ("Content-Type", content_type),
                ("Content-Length", str(len(body_bytes))),
            ],
        )
        return [body_bytes]

    return wsgi_app
