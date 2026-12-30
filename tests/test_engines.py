"""Offline engine contract and boundary tests; no desktop input or capture."""

import io
from pathlib import Path
import sys
import threading
import unittest
from unittest.mock import patch

from noca_assistant.engines import EngineError, EngineResult, FreefallEngine, NocaController
from noca_assistant.engines.freefall import _child_environment


class FreefallTests(unittest.TestCase):
    def test_modes_consent_and_target_are_not_bypassed(self):
        engine = FreefallEngine()
        for kwargs in ({"mode": "drive", "share_screen": True}, {}, {"mode": "background"}):
            with self.subTest(kwargs=kwargs), self.assertRaises(EngineError):
                engine.command("test", "notepad", **kwargs)
        with self.assertRaises(EngineError):
            engine.command("test", None, share_screen=True)
        for target in ("WindowsTerminal.exe", "ApplicationFrameHost", "--yes", "a\n--yes"):
            with self.subTest(target=target), self.assertRaises(EngineError):
                engine.command("test", target, share_screen=True)

    def test_untrusted_text_stays_one_argument(self):
        task = 'type hello & echo unwanted; $(Get-Content file) --mode drive'
        args = FreefallEngine().command(task, "notepad", share_screen=True)
        self.assertEqual(args[args.index("--text") + 1], task)
        self.assertEqual(args.count("--mode"), 1)
        self.assertNotIn("--show-password-managers", args)
        self.assertIn("--yes", args)

    def test_fake_does_not_silently_grant_real_screen_consent(self):
        args = FreefallEngine().command("test", "FixtureApp", fake=True)
        self.assertIn("--fake", args)
        self.assertNotIn("--yes", args)

    def test_brain_is_literal_loopback_and_exact_path(self):
        for url in ("ws://example.org:8765/v1/session", "ws://localhost:8765/v1/session",
                    "ws://127.0.0.1:8765/other", "ws://u:p@127.0.0.1:8765/v1/session",
                    "ws://127.0.0.1:8765/v1/session?token=secret", "ws://127.0.0.1:x/v1/session"):
            with self.subTest(url=url), self.assertRaises(EngineError):
                FreefallEngine(brain_url=url)

    def test_budget_and_missing_install_have_safe_errors(self):
        for seconds in (0, 601, True, 1.5):
            with self.subTest(seconds=seconds), self.assertRaises(EngineError):
                FreefallEngine(seconds=seconds)
        engine = FreefallEngine(Path("/unavailable/freefall-windows.exe").absolute())
        with self.assertRaisesRegex(EngineError, "not installed"):
            engine.run("test", "FixtureApp", fake=True)

    def test_child_has_no_provider_secrets_or_injection_environment(self):
        env = _child_environment({"SystemRoot": "C:/Windows", "PATH": "os-path",
                                  "GEMINI_API_KEY": "sensitive", "PYTHONPATH": "untrusted",
                                  "HTTP_PROXY": "remote", "OTHER_SECRET": "private"}, "owner-token")
        self.assertEqual(env, {"SystemRoot": "C:/Windows", "PATH": "os-path", "FREEFALL_OWNER_TOKEN": "owner-token"})

    def test_pre_cancel_never_launches(self):
        cancelled = threading.Event()
        cancelled.set()
        with patch("subprocess.Popen") as launch:
            result = FreefallEngine().run("test", "FixtureApp", fake=True, cancel_event=cancelled)
        launch.assert_not_called()
        self.assertEqual(result.status, "cancelled")

    def test_native_process_is_shell_free_and_output_redacted(self):
        class FakeProcess:
            def __init__(self):
                self.stdout = io.StringIO("test secret-test-value\n")
                self.returncode = 0
            def poll(self):
                return self.returncode
        engine = FreefallEngine(sys.executable, owner_token="owner" * 8,
                                environ={"NVIDIA_API_KEY": "secret-test-value"})
        with patch("subprocess.Popen", return_value=FakeProcess()) as launch:
            result = engine.run("test", "FixtureApp", fake=True)
        self.assertFalse(launch.call_args.kwargs["shell"])
        self.assertNotIn("NVIDIA_API_KEY", launch.call_args.kwargs["env"])
        self.assertEqual(launch.call_args.kwargs["env"]["FREEFALL_OWNER_BRAIN"], engine.brain_url)
        self.assertEqual(launch.call_args.kwargs["env"]["FREEFALL_OWNER_TOKEN"], "owner" * 8)
        self.assertEqual(result.status, "finished")
        self.assertNotIn("secret-test-value", result.output)
        self.assertNotIn("test", repr(EngineResult("finished", "ok", "private test content")))


class FakeController:
    def __init__(self):
        self.requests = []
        self.protected = False
        self.failed_action = False

    def __call__(self, method, path, body):
        self.requests.append((method, path, body))
        if path.startswith("/accessibility/windows?"):
            data = {"roots": [{"root_id": "window-1", "capabilities": ["semantic_observe", "semantic_action"]}]}
        elif path in {"/accessibility/snapshot"} or path.startswith("/screenshot/?"):
            data = {"state": {"header": {"state_id": "state-1", "root_id": "window-1"}}}
        elif path == "/accessibility/search":
            data = {"matches": [{"node": {"ref": "node-1", "protected": self.protected,
                                           "actions": ["set_text", "press"], "enabled": True}}]}
        elif path == "/actions":
            if self.failed_action:
                raise EngineError("Unknown action outcome")
            data = {"results": [{"execution": {"status": "dispatched"}, "cleanup": {"status": "completed"}}]}
        else:
            data = {"ready": True}
        return {"ok": True, "data": data}


class NocaTests(unittest.TestCase):
    def setUp(self):
        self.transport = FakeController()
        self.client = NocaController(transport=self.transport)

    def observe(self):
        self.client.windows("notepad")
        self.client.snapshot("window-1")
        self.client.search("state-1", "Name")

    def test_https_loopback_origin_required(self):
        for url in ("http://127.0.0.1:8000", "https://example.com:8000", "https://localhost:8000/path",
                    "https://u:p@localhost:8000", "https://localhost:8000?x=y"):
            with self.subTest(url=url), self.assertRaises(EngineError):
                NocaController(url)

    def test_never_observes_an_unselected_root(self):
        with self.assertRaises(EngineError):
            self.client.snapshot("window-1")
        self.assertEqual(self.transport.requests, [])
        self.client.windows("notepad")
        with self.assertRaises(EngineError):
            self.client.screenshot("window-2")

    def test_root_filter_is_encoded_not_interpreted(self):
        self.client.windows("notepad&pid=other")
        self.assertEqual(self.transport.requests[0][1], "/accessibility/windows?app=notepad%26pid%3Dother")

    def test_action_needs_observation_known_ref_and_approval(self):
        self.observe()
        with self.assertRaises(EngineError):
            self.client.act("state-1", "node-1", "press")
        with self.assertRaises(EngineError):
            self.client.act("state-1", "node-2", "press", confirmed=True)
        with self.assertRaises(EngineError):
            self.client.act("state-1", "node-1", "hotkey", confirmed=True)
        self.assertFalse(any(path == "/actions" for _, path, _ in self.transport.requests))

    def test_protected_controls_never_receive_actions(self):
        self.transport.protected = True
        self.observe()
        with self.assertRaises(EngineError):
            self.client.act("state-1", "node-1", "set_text", text="secret", confirmed=True)

    def test_success_uses_real_upstream_transaction_shape_and_consumes_state(self):
        self.observe()
        result = self.client.act("state-1", "node-1", "set_text", text="hello", confirmed=True)
        method, path, body = self.transport.requests[-1]
        self.assertEqual((method, path), ("POST", "/actions"))
        self.assertEqual(body["actions"], [{"action": "set_text", "target": {"ref": "node-1"}, "text": "hello"}])
        self.assertTrue(body["idempotency_key"])
        self.assertEqual(result["results"][0]["execution"]["status"], "dispatched")
        with self.assertRaises(EngineError):
            self.client.act("state-1", "node-1", "press", confirmed=True)

    def test_unknown_outcome_is_not_retried_and_state_is_consumed(self):
        self.observe()
        self.transport.failed_action = True
        with self.assertRaises(EngineError):
            self.client.act("state-1", "node-1", "press", confirmed=True)
        with self.assertRaises(EngineError):
            self.client.act("state-1", "node-1", "press", confirmed=True)
        self.assertEqual(sum(path == "/actions" for _, path, _ in self.transport.requests), 1)

    def test_changed_target_invalidates_previous_state(self):
        self.observe()
        self.client.windows("calculator")
        with self.assertRaises(EngineError):
            self.client.search("state-1", "Name")


if __name__ == "__main__":
    unittest.main()
