import json
import threading
import unittest
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

from noca_assistant.providers import (
    HttpResponse, KeyConfig, ProviderConfig, ProviderError, ProviderRouter, RequestSpec,
)
from noca_assistant.providers.router import _transport


def provider(name="first", keys=("KEY_A", "KEY_B"), scope="shared", kind="openai", images=True):
    return ProviderConfig(name, kind, "test-model", "https://example.invalid/v1",
                          tuple(KeyConfig(key, scope) for key in keys), images)


def ok(text="done"):
    return HttpResponse(200, {}, json.dumps({"choices": [{"message": {"content": text},
                        "finish_reason": "stop"}], "usage": {"total_tokens": 5}}).encode())


class ScriptedTransport:
    def __init__(self, *responses):
        self.responses = iter(responses)
        self.requests = []

    def __call__(self, request):
        self.requests.append(request)
        result = next(self.responses)
        if isinstance(result, Exception):
            raise result
        return result


class ProviderTests(unittest.TestCase):
    def test_primary_auth_failure_uses_next_key_and_disables_bad_key(self):
        transport = ScriptedTransport(HttpResponse(401), ok(), ok())
        router = ProviderRouter([provider()], environ={"KEY_A": "secret-a", "KEY_B": "secret-b"}, transport=transport)
        self.assertEqual(router.complete([{"role": "user", "content": "hello"}]).key_env, "KEY_B")
        router.complete([{"role": "user", "content": "again"}])
        self.assertEqual([r.headers["Authorization"] for r in transport.requests],
                         ["Bearer secret-a", "Bearer secret-b", "Bearer secret-b"])

    def test_shared_quota_cooldown_skips_sibling_keys_and_recovers(self):
        now = [100.0]
        transport = ScriptedTransport(HttpResponse(429, {"Retry-After": "120"}), ok(), ok())
        backup = provider("backup", ("KEY_C",), "other")
        router = ProviderRouter([provider(), backup], environ={"KEY_A": "a", "KEY_B": "b", "KEY_C": "c"},
                                transport=transport, clock=lambda: now[0])
        first = router.complete([{"role": "user", "content": "hi"}])
        self.assertEqual((first.key_env, first.attempts), ("KEY_C", 2))
        self.assertEqual(router.status()[1]["cooldown_seconds"], 120)
        now[0] += 121
        self.assertEqual(router.complete([{"role": "user", "content": "hi"}]).key_env, "KEY_A")

    def test_no_default_scope_key_quota_evasion(self):
        transport = ScriptedTransport(HttpResponse(429))
        router = ProviderRouter([provider(scope="")], environ={"KEY_A": "a", "KEY_B": "b"}, transport=transport)
        with self.assertRaises(ProviderError) as error:
            router.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(error.exception.attempts, 1)

    def test_round_robin_rotates_start(self):
        transport = ScriptedTransport(ok(), ok(), ok())
        router = ProviderRouter([provider()], strategy="round-robin", environ={"KEY_A": "a", "KEY_B": "b"}, transport=transport)
        keys = [router.complete([{"role": "user", "content": "hi"}]).key_env for _ in range(3)]
        self.assertEqual(keys, ["KEY_A", "KEY_B", "KEY_A"])

    def test_missing_key_and_nonvision_provider_are_skipped(self):
        transport = ScriptedTransport(ok())
        router = ProviderRouter([provider(images=False), provider("vision", ("KEY_C",), "other")],
                                environ={"KEY_B": "b", "KEY_C": "c"}, transport=transport)
        message = {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}]}
        self.assertEqual(router.complete([message]).provider, "vision")
        self.assertEqual(len(transport.requests), 1)

    def test_attempt_budget_and_redacted_error(self):
        transport = ScriptedTransport(RuntimeError("secret-a sensitive response"), ok())
        router = ProviderRouter([provider()], environ={"KEY_A": "secret-a", "KEY_B": "b"}, transport=transport, max_attempts=1)
        with self.assertRaises(ProviderError) as error:
            router.complete([{"role": "user", "content": "private prompt"}])
        self.assertNotIn("secret-a", str(error.exception))
        self.assertNotIn("private prompt", repr(transport.requests[0]))
        self.assertNotIn("secret-a", repr(transport.requests[0]))
        self.assertEqual(error.exception.attempts, 1)

    def test_cancel_before_request(self):
        event = threading.Event()
        event.set()
        transport = ScriptedTransport(ok())
        router = ProviderRouter([provider()], environ={"KEY_A": "a"}, transport=transport)
        with self.assertRaises(ProviderError) as error:
            router.complete([{"role": "user", "content": "hi"}], cancel=event)
        self.assertEqual(error.exception.code, "cancelled")
        self.assertEqual(len(transport.requests), 0)

    def test_cancel_during_request_discards_result(self):
        event = threading.Event()
        def transport(request):
            event.set()
            return ok()
        router = ProviderRouter([provider()], environ={"KEY_A": "a"}, transport=transport)
        with self.assertRaises(ProviderError) as error:
            router.complete([{"role": "user", "content": "hi"}], cancel=event)
        self.assertEqual(error.exception.code, "cancelled")

    def test_bad_request_is_not_retried(self):
        transport = ScriptedTransport(HttpResponse(400, {}, b"secret-a"), ok())
        router = ProviderRouter([provider()], environ={"KEY_A": "secret-a", "KEY_B": "b"}, transport=transport)
        with self.assertRaises(ProviderError) as error:
            router.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(error.exception.status, 400)
        self.assertEqual(len(transport.requests), 1)
        self.assertNotIn("secret-a", str(error.exception))

    def test_truncated_plan_is_rejected(self):
        response = HttpResponse(200, {}, b'{"choices":[{"message":{"content":"click 1"},"finish_reason":"length"}]}')
        router = ProviderRouter([provider()], environ={"KEY_A": "a"}, transport=ScriptedTransport(response))
        with self.assertRaises(ProviderError) as error:
            router.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(error.exception.code, "truncated_response")

    def test_gemini_conversion_and_thought_filter(self):
        response = HttpResponse(200, {}, json.dumps({"candidates": [{"finishReason": "STOP", "content": {"parts": [
            {"text": "private reasoning", "thought": True}, {"text": "done"}]}}]}).encode())
        transport = ScriptedTransport(response)
        router = ProviderRouter([provider(kind="gemini")], environ={"KEY_A": "a"}, transport=transport)
        result = router.complete([{"role": "system", "content": "instructions"},
                                  {"role": "user", "content": [{"type": "text", "text": "look"},
                                   {"type": "image_url", "image_url": {"url": "data:image/png;base64,YQ=="}}]}])
        self.assertEqual(result.text, "done")
        payload = json.loads(transport.requests[0].body)
        self.assertEqual(payload["systemInstruction"]["parts"][0]["text"], "instructions")
        self.assertEqual(payload["contents"][0]["parts"][1]["inlineData"]["mimeType"], "image/png")
        self.assertNotIn("a", transport.requests[0].url.split("?")[1:] )
        self.assertEqual(transport.requests[0].headers["x-goog-api-key"], "a")

    def test_config_rejects_insecure_and_credential_urls(self):
        for url in ["http://example.com/v1", "https://user:password@example.com/v1", "https://example.com?key=secret"]:
            with self.assertRaises(ValueError):
                ProviderConfig("bad", "openai", "model", url, (KeyConfig("KEY_A"),))
        with self.assertRaises(ValueError):
            KeyConfig("literal-key-should-not-work")

    def test_forbidden_scope_not_retried_through_sibling(self):
        transport = ScriptedTransport(HttpResponse(403))
        router = ProviderRouter([provider()], environ={"KEY_A": "a", "KEY_B": "b"}, transport=transport)
        with self.assertRaises(ProviderError):
            router.complete([{"role": "user", "content": "hi"}])
        self.assertEqual(len(transport.requests), 1)

    def test_transport_does_not_follow_redirect_with_credentials(self):
        paths = []

        class Handler(BaseHTTPRequestHandler):
            def do_POST(self):
                paths.append(self.path)
                self.send_response(307)
                self.send_header("Location", "/credential-trap")
                self.end_headers()

            def log_message(self, *args):
                pass

        server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        worker = threading.Thread(target=server.serve_forever, daemon=True)
        worker.start()
        try:
            response = _transport(RequestSpec(
                f"http://127.0.0.1:{server.server_port}/start",
                {"Authorization": "Bearer test-placeholder"}, b"{}", 2,
            ))
            self.assertEqual(response.status, 307)
            self.assertEqual(paths, ["/start"])
        finally:
            server.shutdown()
            server.server_close()
            worker.join(timeout=2)


if __name__ == "__main__":
    unittest.main()
