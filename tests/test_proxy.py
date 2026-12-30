import http.client
import json
import socket
import threading
import unittest

from noca_assistant.providers import Completion, ProviderError
from noca_assistant.proxy import ProviderBridge


class FakeRouter:
    def __init__(self):
        self.calls = []
        self.error = None
        self.started = None
        self.release = None

    def complete(self, messages, **kwargs):
        self.calls.append((messages, kwargs))
        if self.started:
            self.started.set()
            self.release.wait(timeout=3)
        if self.error:
            raise self.error
        return Completion("say done", "fake", "test-model", "DEMO_KEY", 1, {})


class ProxyTests(unittest.TestCase):
    def setUp(self):
        self.router = FakeRouter()
        self.bridge = ProviderBridge(self.router, max_requests=5, max_tokens=100)
        self.bridge.__enter__()

    def tearDown(self):
        self.bridge.__exit__(None, None, None)

    def request(self, payload=None, *, token=True, headers=None, method="POST", path="/v1/chat/completions"):
        connection = http.client.HTTPConnection("127.0.0.1", self.bridge.port, timeout=5)
        request_headers = {"Content-Type": "application/json"}
        if token:
            request_headers["Authorization"] = f"Bearer {self.bridge.token}"
        request_headers.update(headers or {})
        body = json.dumps(payload or {"messages": [{"role": "user", "content": "test"}]}).encode()
        connection.request(method, path, body=body, headers=request_headers)
        response = connection.getresponse()
        result = (response.status, response.getheader("Content-Type"), response.read().decode())
        connection.close()
        return result

    def test_authorization_origin_and_host_required(self):
        for options in [{"token": False}, {"headers": {"Origin": "https://example.invalid"}},
                        {"headers": {"Host": "malicious.invalid"}},
                        {"headers": {"Authorization": "Bearer wrong"}}]:
            with self.subTest(options=options):
                self.assertEqual(self.request(**options)[0], 401)
        self.assertEqual(len(self.router.calls), 0)

    def test_duplicate_authorization_and_ambiguous_framing_rejected(self):
        for extra, expected in [(f"Authorization: Bearer {self.bridge.token}\r\n", 401),
                                ("Content-Length: 2\r\n", 400),
                                ("Transfer-Encoding: chunked\r\n", 400)]:
            request = (f"POST /v1/chat/completions HTTP/1.1\r\nHost: 127.0.0.1:{self.bridge.port}\r\n"
                       f"Authorization: Bearer {self.bridge.token}\r\nContent-Type: application/json\r\n"
                       f"Content-Length: 2\r\n{extra}\r\n{{}}")
            with socket.create_connection(("127.0.0.1", self.bridge.port), timeout=3) as connection:
                connection.sendall(request.encode())
                status = connection.recv(200).split(b"\r\n", 1)[0]
            self.assertIn(str(expected).encode(), status)
        self.assertEqual(len(self.router.calls), 0)

    def test_stream_response_matches_freefall_contract_and_caps_tokens(self):
        status, content_type, body = self.request({"messages": [{"role": "user", "content": "test"}],
                                                  "max_tokens": 9000, "stream": True})
        self.assertEqual((status, content_type), (200, "text/event-stream"))
        events = [line[6:] for line in body.splitlines() if line.startswith("data: ")]
        self.assertEqual(events[-1], "[DONE]")
        self.assertEqual(json.loads(events[0])["choices"][0]["delta"]["content"], "say done")
        self.assertEqual(self.router.calls[0][1]["max_tokens"], 100)

    def test_malformed_content_and_remote_images_never_reach_router(self):
        invalid_messages = [
            [{"role": "user", "content": None}],
            [{"role": "user", "content": [{"type": "image_url", "image_url": {"url": "https://example.invalid/private"}}]}],
            [{"role": "user", "content": [{"type": "text", "text": {"nested": "object"}}]}],
            [{"role": "user", "content": "hello", "tool_calls": []}],
        ]
        for messages in invalid_messages:
            with self.subTest(messages=messages):
                self.assertEqual(self.request({"messages": messages})[0], 400)
        self.assertEqual(self.router.calls, [])

    def test_invalid_temperature_is_rejected(self):
        for temperature in [True, float("nan"), "0.2", -1]:
            with self.subTest(temperature=temperature):
                self.assertEqual(self.request({"messages": [{"role": "user", "content": "test"}],
                                              "temperature": temperature})[0], 400)
        self.assertEqual(self.router.calls, [])

    def test_request_budget_and_cancellation_stop_inference(self):
        self.bridge.max_requests = 1
        self.assertEqual(self.request()[0], 200)
        self.assertEqual(self.request()[0], 429)
        self.bridge.cancel.set()
        self.assertEqual(self.request()[0], 409)
        self.assertEqual(len(self.router.calls), 1)

    def test_provider_failure_does_not_echo_private_exception(self):
        self.router.error = RuntimeError("private-placeholder-value")
        status, _, body = self.request()
        self.assertEqual(status, 500)
        self.assertNotIn("private-placeholder-value", body)
        self.router.error = ProviderError("network_error")
        self.assertEqual(self.request()[0], 503)

    def test_only_one_generation_runs_at_once(self):
        self.router.started = threading.Event()
        self.router.release = threading.Event()
        replies = []
        worker = threading.Thread(target=lambda: replies.append(self.request()))
        worker.start()
        try:
            self.assertTrue(self.router.started.wait(timeout=2))
            self.assertEqual(self.request()[0], 429)
        finally:
            self.router.release.set()
            worker.join(timeout=3)
        self.assertEqual(replies[0][0], 200)
        self.assertEqual(len(self.router.calls), 1)

    def test_cancelled_inflight_result_is_discarded(self):
        self.router.started = threading.Event()
        self.router.release = threading.Event()
        replies = []
        worker = threading.Thread(target=lambda: replies.append(self.request()))
        worker.start()
        try:
            self.assertTrue(self.router.started.wait(timeout=2))
            self.bridge.cancel.set()
        finally:
            self.router.release.set()
            worker.join(timeout=3)
        self.assertEqual(replies[0][0], 409)
        self.assertNotIn("say done", replies[0][2])

    def test_normal_bridge_shutdown_preserves_supplied_task_cancel_event(self):
        external_cancel = threading.Event()
        with ProviderBridge(FakeRouter(), cancel=external_cancel) as bridge:
            self.assertFalse(external_cancel.is_set())
            self.assertFalse(bridge._request_cancel.is_set())
        self.assertFalse(external_cancel.is_set())
        self.assertTrue(bridge._request_cancel.is_set())


if __name__ == "__main__":
    unittest.main()
