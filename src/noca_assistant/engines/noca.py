"""A narrow client for NVIDIA NOCA's native computer controller HTTPS API.

No CLI, browser or terminal controller is exposed. State-bound semantic actions
need an explicit approval and a target observed by this client. There are no
automatic mutation retries, including after a timeout with an unknown outcome.
"""

from __future__ import annotations

import json
import os
from pathlib import Path
import re
import ssl
from typing import Any, Callable, Mapping
from urllib.error import HTTPError, URLError
from urllib.parse import urlencode, urlsplit
from urllib.request import HTTPSHandler, HTTPRedirectHandler, ProxyHandler, Request, build_opener
import uuid

from .freefall import EngineError


class _NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        return None


def _identifier(value: str) -> str:
    if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_.:-]{1,256}", value):
        raise EngineError("Invalid controller observation identifier.")
    return value


class NocaController:
    """Local, TLS-verified controller connection with in-memory observations.

    token_env names an environment variable containing the client bearer token;
    ca_file trusts the independently configured controller's certificate. Neither
    secret values nor HTTP response bodies are placed in exception messages.
    """

    def __init__(self, base_url: str = "https://127.0.0.1:8000", *,
                 token_env: str = "NOCA_CONTROLLER_TOKEN", ca_file: str | Path | None = None,
                 timeout: float = 20, environ: Mapping[str, str] | None = None,
                 transport: Callable[[str, str, dict | None], dict] | None = None) -> None:
        try:
            parsed = urlsplit(base_url)
            port = parsed.port
        except ValueError:
            raise EngineError("Invalid NOCA controller address.") from None
        if (parsed.scheme != "https" or parsed.hostname not in {"127.0.0.1", "::1", "localhost"}
                or parsed.username or parsed.password or parsed.query or parsed.fragment
                or parsed.path not in {"", "/"} or port is None):
            raise EngineError("NOCA controller requires a local HTTPS origin with an explicit port.")
        if not isinstance(timeout, (int, float)) or isinstance(timeout, bool) or not 1 <= timeout <= 60:
            raise EngineError("Controller timeout must be 1–60 seconds.")
        self.base_url = base_url.rstrip("/")
        self.timeout = timeout
        self._environ = dict(os.environ if environ is None else environ)
        self._token_env = token_env
        self._transport = transport
        self._roots: set[str] = set()
        self._states: dict[str, str] = {}
        self._nodes: dict[str, dict[str, dict]] = {}
        try:
            context = ssl.create_default_context(cafile=str(ca_file) if ca_file else None)
        except (OSError, ssl.SSLError):
            raise EngineError("Cannot load the controller CA certificate.") from None
        self._opener = build_opener(ProxyHandler({}), HTTPSHandler(context=context), _NoRedirect())

    def _request(self, method: str, path: str, body: dict | None = None) -> dict:
        if self._transport:
            envelope = self._transport(method, path, body)
        else:
            token = self._environ.get(self._token_env, "")
            if not token or "\r" in token or "\n" in token:
                raise EngineError("Set the configured NOCA controller token environment variable.")
            headers = {"Authorization": "Bearer " + token, "Accept": "application/json"}
            data = None
            if body is not None:
                headers["Content-Type"] = "application/json"
                data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            request = Request(self.base_url + path, data=data, method=method, headers=headers)
            try:
                with self._opener.open(request, timeout=self.timeout) as response:
                    raw = response.read(16 * 1024 * 1024 + 1)
                    if len(raw) > 16 * 1024 * 1024:
                        raise EngineError("Controller response exceeds the local size limit.")
                    envelope = json.loads(raw)
            except HTTPError as exc:
                raise EngineError(f"Controller refused the request (HTTP {exc.code}).") from None
            except (OSError, URLError, TimeoutError):
                raise EngineError("Controller connection failed. Action outcome may be unknown; observe before retrying.") from None
            except (ValueError, UnicodeError):
                raise EngineError("Controller returned invalid JSON.") from None
        if not isinstance(envelope, dict) or envelope.get("ok") is not True or not isinstance(envelope.get("data"), dict):
            raise EngineError("Controller returned an unsuccessful or invalid response.")
        return envelope["data"]

    def health(self) -> dict:
        return self._request("GET", "/health/ready")

    def windows(self, app: str) -> list[dict]:
        if not isinstance(app, str) or not app.strip() or len(app) > 128:
            raise EngineError("Choose an application before observing its windows.")
        data = self._request("GET", "/accessibility/windows?" + urlencode({"app": app}))
        roots = data.get("roots")
        if not isinstance(roots, list):
            raise EngineError("Controller returned an invalid window list.")
        self._roots = {_identifier(root["root_id"]) for root in roots
                       if isinstance(root, dict) and isinstance(root.get("root_id"), str)}
        self._states.clear()
        self._nodes.clear()
        return roots

    def _root(self, root_id: str) -> str:
        _identifier(root_id)
        if root_id not in self._roots:
            raise EngineError("Discover the target application's window before observing it.")
        return root_id

    def snapshot(self, root_id: str) -> dict:
        root_id = self._root(root_id)
        data = self._request("POST", "/accessibility/snapshot", {
            "scope": {"type": "root", "root_id": root_id}, "view": "actionable",
            "retain": True, "max_nodes": 1000, "max_depth": 25,
        })
        return self._retain_state(data, root_id)

    def screenshot(self, root_id: str) -> dict:
        root_id = self._root(root_id)
        data = self._request("GET", "/screenshot/?" + urlencode({"root_id": root_id}))
        return self._retain_state(data, root_id)

    def _retain_state(self, data: dict, root_id: str) -> dict:
        state = data.get("state")
        header = state.get("header", {}) if isinstance(state, dict) else {}
        if header.get("root_id") != root_id:
            raise EngineError("Controller observation did not match the requested window.")
        state_id = _identifier(header.get("state_id"))
        if len(self._states) >= 8:
            oldest = next(iter(self._states))
            self._states.pop(oldest)
            self._nodes.pop(oldest, None)
        self._states[state_id] = root_id
        self._nodes[state_id] = {}
        return state

    def search(self, state_id: str, query: str) -> dict:
        self._state(state_id)
        if not isinstance(query, str) or not query.strip() or len(query) > 4096:
            raise EngineError("Provide a bounded semantic search query.")
        data = self._request("POST", "/accessibility/search", {"state_id": state_id, "query": query, "limit": 200})
        for match in data.get("matches", []):
            node = match.get("node", {}) if isinstance(match, dict) else {}
            if isinstance(node.get("ref"), str):
                self._nodes[state_id][_identifier(node["ref"])] = node
        return data

    def _state(self, state_id: str) -> str:
        _identifier(state_id)
        if state_id not in self._states:
            raise EngineError("Use a fresh observation obtained by this controller client.")
        return state_id

    def act(self, state_id: str, ref: str, action: str, *, text: str | None = None,
            confirmed: bool = False) -> dict:
        self._state(state_id)
        _identifier(ref)
        if confirmed is not True:
            raise EngineError("A separate explicit approval is required for every controller action.")
        if action not in {"press", "focus", "set_text", "select", "expand", "collapse"}:
            raise EngineError("This controller action is not enabled.")
        node = self._nodes[state_id].get(ref)
        if not node or node.get("protected") is not False or action not in node.get("actions", []):
            raise EngineError("Target was not observed as an unprotected control supporting this action.")
        if node.get("enabled") is False or node.get("visible") is False:
            raise EngineError("Target control is not available for interaction.")
        item: dict[str, Any] = {"action": action, "target": {"ref": ref}}
        if action == "set_text":
            if not isinstance(text, str) or len(text) > 4000 or "\x00" in text:
                raise EngineError("Text must be at most 4000 characters without null bytes.")
            item["text"] = text
        elif text is not None:
            raise EngineError("Text is only accepted by set_text actions.")
        # Consume the snapshot before dispatch. Any response/timeout requires a
        # fresh observation; retrying an uncertain mutation is never automatic.
        self._states.pop(state_id)
        self._nodes.pop(state_id)
        return self._request("POST", "/actions", {
            "state_id": state_id, "idempotency_key": str(uuid.uuid4()),
            "deadline_ms": min(30000, int(self.timeout * 1000)), "actions": [item],
        })
