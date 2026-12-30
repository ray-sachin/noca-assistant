"""Per-run, authenticated loopback bridge for Freefall's compatible provider."""
from __future__ import annotations

import hmac
import json
import math
import re
import secrets
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from .providers import ProviderError


class _RequestCancellation:
    """Combine user cancellation and bridge shutdown without mutating either."""

    def __init__(self, user_event, shutdown_event):
        self.user_event = user_event
        self.shutdown_event = shutdown_event

    def is_set(self):
        return self.user_event.is_set() or self.shutdown_event.is_set()


def _messages(payload):
    messages = payload.get("messages")
    if not isinstance(messages, list) or not 1 <= len(messages) <= 256:
        raise ValueError
    for message in messages:
        if (not isinstance(message, dict) or set(message) - {"role", "content"}
                or message.get("role") not in {"system", "user", "assistant"}):
            raise ValueError
        content = message.get("content")
        if isinstance(content, str):
            continue
        if not isinstance(content, list) or not 1 <= len(content) <= 32:
            raise ValueError
        for part in content:
            if not isinstance(part, dict):
                raise ValueError
            if part.get("type") == "text":
                if set(part) != {"type", "text"} or not isinstance(part["text"], str):
                    raise ValueError
            elif part.get("type") == "image_url":
                image = part.get("image_url")
                if (set(part) != {"type", "image_url"} or not isinstance(image, dict)
                        or set(image) - {"url", "detail"} or not isinstance(image.get("url"), str)
                        or not re.fullmatch(r"data:image/(?:png|jpeg|webp);base64,[A-Za-z0-9+/=\r\n]+", image["url"])):
                    raise ValueError
            else:
                raise ValueError
    return messages


class _LocalServer(ThreadingHTTPServer):
    """Bound simultaneous sockets, including callers without the run token."""

    daemon_threads = True

    def __init__(self, *args, **kwargs):
        self._connections = threading.BoundedSemaphore(8)
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        if not self._connections.acquire(blocking=False):
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            self._connections.release()
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            self._connections.release()

    def handle_error(self, request, client_address):
        pass  # Never print an exception that might include provider/private data.


class ProviderBridge:
    def __init__(self, router, *, cancel=None, max_requests=24, max_tokens=2048, on_route=None):
        if (isinstance(max_requests, bool) or not isinstance(max_requests, int) or not 1 <= max_requests <= 100
                or isinstance(max_tokens, bool) or not isinstance(max_tokens, int) or not 1 <= max_tokens <= 32768):
            raise ValueError("Invalid bridge budgets.")
        self.router = router
        self.cancel = cancel if cancel is not None else threading.Event()
        self._shutdown = threading.Event()
        self._request_cancel = _RequestCancellation(self.cancel, self._shutdown)
        self.max_requests = max_requests
        self.max_tokens = max_tokens
        self.on_route = on_route or (lambda _: None)
        self.token = secrets.token_urlsafe(32)
        self.requests = 0
        self._lock = threading.Lock()
        self._slots = threading.BoundedSemaphore(1)
        bridge = self

        class Handler(BaseHTTPRequestHandler):
            protocol_version = "HTTP/1.1"

            def setup(self):
                super().setup()
                self.connection.settimeout(10)

            def log_message(self, *_):
                pass  # No prompts, paths, credentials or headers in logs.

            def send_json(self, status, data):
                body = json.dumps(data).encode()
                self.send_response(status)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                self.send_header("Connection", "close")
                self.end_headers()
                self.wfile.write(body)
                self.close_connection = True

            def authorized(self):
                hosts = self.headers.get_all("Host", [])
                auth = self.headers.get_all("Authorization", [])
                if (self.headers.get("Origin") is not None or len(hosts) != 1
                        or hosts[0] != f"127.0.0.1:{bridge.port}" or len(auth) != 1
                        or not hmac.compare_digest(auth[0].encode(), f"Bearer {bridge.token}".encode())):
                    self.send_json(401, {"error": {"message": "Unauthorized local request."}})
                    return False
                return True

            def do_GET(self):
                if not self.authorized():
                    return
                if self.path != "/v1/models":
                    self.send_json(404, {"error": {"message": "Unknown endpoint."}})
                    return
                self.send_json(200, {"object": "list", "data": [{"id": "noca-router", "object": "model"}]})

            def do_POST(self):
                if not self.authorized():
                    return
                if self.path != "/v1/chat/completions":
                    self.send_json(404, {"error": {"message": "Unknown endpoint."}})
                    return
                lengths = self.headers.get_all("Content-Length", [])
                try:
                    if len(lengths) != 1 or self.headers.get("Transfer-Encoding"):
                        raise ValueError
                    length = int(lengths[0])
                    if not 1 <= length <= 8 * 1024 * 1024:
                        raise ValueError
                    if self.headers.get_content_type() != "application/json":
                        raise ValueError
                except ValueError:
                    self.send_json(400, {"error": {"message": "Invalid request framing."}})
                    return
                if not bridge._slots.acquire(blocking=False):
                    self.send_json(429, {"error": {"message": "A request is already running."}})
                    return
                try:
                    if bridge._request_cancel.is_set():
                        self.send_json(409, {"error": {"message": "Task cancelled."}})
                        return
                    with bridge._lock:
                        if bridge.requests >= bridge.max_requests:
                            self.send_json(429, {"error": {"message": "Run request budget reached."}})
                            return
                        bridge.requests += 1
                    raw = self.rfile.read(length)
                    if len(raw) != length:
                        raise ValueError
                    payload = json.loads(raw)
                    if not isinstance(payload, dict):
                        raise ValueError
                    messages = _messages(payload)
                    temperature = payload.get("temperature", 0.2)
                    if (isinstance(temperature, bool) or not isinstance(temperature, (int, float))
                            or not 0 <= temperature <= 2 or not math.isfinite(temperature)):
                        raise ValueError
                    if not isinstance(payload.get("stream", False), bool):
                        raise ValueError
                    requested = payload.get("max_tokens", bridge.max_tokens)
                    if isinstance(requested, bool) or not isinstance(requested, int) or requested < 1:
                        raise ValueError
                    result = bridge.router.complete(messages, max_tokens=min(requested, bridge.max_tokens),
                                                    temperature=temperature, cancel=bridge._request_cancel)
                    if bridge._request_cancel.is_set():
                        self.send_json(409, {"error": {"message": "Task cancelled."}})
                        return
                    try:
                        bridge.on_route(f"Model: {result.provider} / {result.model} · attempts: {result.attempts}")
                    except Exception:
                        pass  # A closed status UI must not replay or fail a completed request.
                    if payload.get("stream"):
                        chunk = {"id": "local", "object": "chat.completion.chunk", "model": "noca-router",
                                 "choices": [{"index": 0, "delta": {"content": result.text}, "finish_reason": None}]}
                        stop = {"choices": [{"index": 0, "delta": {}, "finish_reason": "stop"}]}
                        body = (f"data: {json.dumps(chunk)}\n\ndata: {json.dumps(stop)}\n\ndata: [DONE]\n\n").encode()
                        self.send_response(200)
                        self.send_header("Content-Type", "text/event-stream")
                        self.send_header("Content-Length", str(len(body)))
                        self.send_header("Connection", "close")
                        self.end_headers()
                        self.wfile.write(body)
                        self.close_connection = True
                    else:
                        self.send_json(200, {"choices": [{"message": {"role": "assistant", "content": result.text},
                                                         "finish_reason": "stop"}]})
                except ProviderError as exc:
                    self.send_json(503, {"error": {"message": f"Provider unavailable: {exc.code}."}})
                except (ValueError, KeyError, TypeError, AttributeError, RecursionError):
                    self.send_json(400, {"error": {"message": "Invalid generation request."}})
                except (OSError, TimeoutError):
                    self.close_connection = True
                except Exception:
                    self.send_json(500, {"error": {"message": "Local provider request failed."}})
                finally:
                    bridge._slots.release()

        self.server = _LocalServer(("127.0.0.1", 0), Handler)
        self.port = self.server.server_address[1]
        self.thread = threading.Thread(target=self.server.serve_forever, kwargs={"poll_interval": 0.05}, daemon=True)

    @property
    def base_url(self):
        return f"http://127.0.0.1:{self.port}/v1"

    def __enter__(self):
        self.thread.start()
        return self

    def __exit__(self, *_):
        self._shutdown.set()
        self.server.shutdown()
        self.server.server_close()
        self.thread.join(timeout=2)
