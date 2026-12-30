"""Lifecycle tests; native checks opt in and use only synthetic desktop frames."""

import importlib.util
import io
import os
from pathlib import Path
import tempfile
import threading
import tomllib
from types import SimpleNamespace
import unittest
from unittest.mock import patch

from noca_assistant.config import Settings
from noca_assistant.desktop.controller import TaskRequest
from noca_assistant.engines import EngineError, EngineResult
from noca_assistant.runtime import run_task


class Context:
    def __init__(self, approve=True):
        self.cancelled = threading.Event()
        self.approve = approve
        self.prompts = []
        self.events = []

    def confirm(self, prompt):
        self.prompts.append(prompt)
        return self.approve

    def report(self, text):
        self.events.append(text)


class FakeBridge:
    token = "synthetic-local-token"
    base_url = "http://127.0.0.1:54321/v1"

    def __init__(self, *args, **kwargs):
        self.closed = False

    def __enter__(self):
        return self

    def __exit__(self, *args):
        self.closed = True


class FakeProcess:
    def __init__(self):
        self.stdout = io.StringIO("brain listening on ws://127.0.0.1:12345/v1/session\n")
        self.returncode = None
        self.terminated = False

    def poll(self):
        return self.returncode

    def terminate(self):
        self.terminated = True
        self.returncode = -15

    def wait(self, timeout=None):
        return self.returncode


class RuntimeTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.addCleanup(self.temp.cleanup)
        self.root = Path(self.temp.name)
        (self.root / "client.exe").touch()
        self.settings = Settings((), native_client="client.exe")
        self.request = TaskRequest("Test task", "dry-run", "FixtureApp")

    def test_declined_sharing_never_starts_process(self):
        context = Context(approve=False)
        with patch("noca_assistant.runtime.subprocess.Popen") as proc:
            result = run_task(self.root, self.settings, None, self.request, context)
        self.assertEqual(result, "Sharing cancelled.")
        self.assertEqual(len(context.prompts), 1)
        proc.assert_not_called()

    def test_pre_cancel_never_starts_process_or_prompts(self):
        context = Context()
        context.cancelled.set()
        with patch("noca_assistant.runtime.subprocess.Popen") as proc:
            result = run_task(self.root, self.settings, None, self.request, context)
        self.assertEqual(result, "Cancelled before launch.")
        self.assertEqual(context.prompts, [])
        proc.assert_not_called()

    def test_failed_client_becomes_failure_and_brain_stops(self):
        process = FakeProcess()
        context = Context()
        with patch("noca_assistant.runtime.ProviderBridge", FakeBridge), \
                patch("noca_assistant.runtime.subprocess.Popen", return_value=process), \
                patch("noca_assistant.runtime.FreefallEngine") as engine:
            engine.return_value.run.return_value = EngineResult("failed", "Client failed", returncode=1)
            with self.assertRaises(EngineError):
                run_task(self.root, self.settings, None, self.request, context, fake=True)
        self.assertTrue(process.terminated)
        self.assertTrue(process.stdout.closed)

    def test_brain_environment_and_state_are_private(self):
        process = FakeProcess()
        context = Context()
        with patch.dict(os.environ, {"GEMINI_API_KEY": "synthetic-test-key"}), \
                patch("noca_assistant.runtime.ProviderBridge", FakeBridge), \
                patch("noca_assistant.runtime.subprocess.Popen", return_value=process) as proc, \
                patch("noca_assistant.runtime.FreefallEngine") as engine:
            engine.return_value.run.return_value = EngineResult("finished", "Run ended", returncode=0)
            result = run_task(self.root, self.settings, None, self.request, context, fake=True)
        self.assertEqual(result, "Run ended")
        env = proc.call_args.kwargs["env"]
        self.assertNotIn("GEMINI_API_KEY", env)
        self.assertEqual(env["OPENAI_COMPATIBLE_API_KEY"], FakeBridge.token)
        self.assertTrue(env["FREEFALL_OWNER_TOKEN"])
        self.assertIn("fake:demo", proc.call_args.args[0])
        self.assertEqual(context.prompts, [])
        with (self.root / ".local/runtime/freefall.toml").open("rb") as stream:
            data = tomllib.load(stream)
        self.assertFalse(data["log_sessions"])
        self.assertFalse(data["app_notes"])
        self.assertTrue(Path(data["data_dir"]).resolve().is_relative_to(self.root.resolve()))
        self.assertTrue(Path(data["runs_dir"]).resolve().is_relative_to(self.root.resolve()))
        self.assertTrue(process.terminated)


class SyntheticRouter:
    def __init__(self):
        self.calls = []

    def complete(self, messages, **kwargs):
        self.calls.append(messages)
        return SimpleNamespace(text='say "Offline bridge test"\ntype "synthetic test"\ndone "finished"\n',
                               provider="synthetic", model="fixture", attempts=1)


@unittest.skipUnless(os.environ.get("NOCA_NATIVE_TESTS") == "1", "Set NOCA_NATIVE_TESTS=1 for synthetic native integration")
class NativeRuntimeTests(unittest.TestCase):
    def test_real_brain_and_windows_client_with_synthetic_router(self):
        root = Path(__file__).resolve().parents[1]
        settings = Settings((), max_seconds=30)
        if not (root / settings.native_client).is_file() or importlib.util.find_spec("freefall") is None:
            self.skipTest("Run upstream setup first")
        context = Context()
        router = SyntheticRouter()
        result = run_task(root, settings, router, TaskRequest("Demonstrate a greeting", "dry-run", "FixtureApp"),
                          context, fake=True, fake_model=False)
        self.assertIn("run ended", result)
        self.assertTrue(router.calls, "Freefall must route an actual generation request through the local bridge")
        self.assertTrue(any("brain verified" in event for event in context.events))
        self.assertTrue(any("dry run: nothing was typed" in event for event in context.events))
        self.assertEqual(context.prompts, [])
        self.assertFalse(context.cancelled.is_set(), "Successful lifecycle cleanup must not impersonate user cancellation")


if __name__ == "__main__":
    unittest.main()
