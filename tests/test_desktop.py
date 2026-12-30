import json
import os
import queue
import threading
import unittest
from unittest.mock import patch

from noca_assistant.desktop import TaskContext, TaskCoordinator, TaskRequest, WindowsSpeech
from noca_assistant.desktop.voice import SpeechError, _speech_environment


class RequestTests(unittest.TestCase):
    def test_background_requires_explicit_app(self):
        with self.assertRaisesRegex(ValueError, "target app"):
            TaskRequest("type hello", "background")

    def test_drive_cannot_bypass_upstream_consent(self):
        with self.assertRaises(ValueError):
            TaskRequest("click anything", "drive", "notepad")

    def test_target_is_an_executable_name(self):
        for target in ("--fake", "notepad; calc", "C:\\apps\\test.exe", "notepad\x00"):
            with self.subTest(target=target), self.assertRaises(ValueError):
                TaskRequest("hello", "background", target)

    def test_empty_and_oversize_tasks_refused(self):
        for text in ("  ", "x" * 8001, "hello\x00"):
            with self.assertRaises(ValueError):
                TaskRequest(text)


class CoordinatorTests(unittest.TestCase):
    def test_duplicate_runs_refused_and_stop_reaches_worker(self):
        started = threading.Event()
        observed = []

        def task(request, context):
            started.set()
            observed.append(context.cancelled.wait(2))
            return "finished"

        coordinator = TaskCoordinator(task)
        self.assertTrue(coordinator.start(TaskRequest("test")))
        self.assertTrue(started.wait(1))
        self.assertFalse(coordinator.start(TaskRequest("duplicate")))
        coordinator.stop()
        coordinator.join(2)
        self.assertEqual(observed, [True])
        events = []
        while not coordinator.events.empty():
            events.append(coordinator.events.get_nowait())
        self.assertEqual(events[-1].text, "Stopped.")

    def test_confirm_requires_explicit_response(self):
        events = queue.Queue()
        context = TaskContext(threading.Event(), events)
        answers = []
        worker = threading.Thread(target=lambda: answers.append(context.confirm("Send this?")))
        worker.start()
        event = events.get(timeout=1)
        self.assertEqual(event.kind, "confirm")
        self.assertFalse(event.confirmation.approved)
        event.confirmation.respond(True)
        worker.join(1)
        self.assertEqual(answers, [True])

    def test_cancel_unblocks_confirmation_and_denies(self):
        events = queue.Queue()
        cancelled = threading.Event()
        context = TaskContext(cancelled, events)
        answers = []
        worker = threading.Thread(target=lambda: answers.append(context.confirm("Send this?")))
        worker.start()
        event = events.get(timeout=1)
        cancelled.set()
        worker.join(1)
        event.confirmation.respond(True)
        self.assertEqual(answers, [False])
        self.assertFalse(event.confirmation.approved)

    def test_timeout_denies_without_user_action(self):
        context = TaskContext(threading.Event(), queue.Queue(), confirm_timeout=0.01)
        self.assertFalse(context.confirm("Sensitive step"))

    def test_errors_do_not_expose_exception_body(self):
        def task(request, context):
            raise RuntimeError("private runtime detail")

        coordinator = TaskCoordinator(task)
        coordinator.start(TaskRequest("test"))
        coordinator.join(1)
        messages = []
        while not coordinator.events.empty():
            messages.append(coordinator.events.get_nowait().text)
        self.assertNotIn("private runtime detail", " ".join(messages))


class SpeechTests(unittest.TestCase):
    @staticmethod
    def speech(response):
        return WindowsSpeech(runner=lambda script, cancel, timeout: json.dumps(response))

    def test_recognized_text(self):
        result = self.speech({"text": " open notepad ", "confidence": 0.9}).listen(threading.Event())
        self.assertEqual(result, "open notepad")

    def test_uncertain_speech_refused(self):
        with self.assertRaisesRegex(SpeechError, "clearly"):
            self.speech({"text": "ambiguous", "confidence": 0.1}).listen(threading.Event())

    def test_bad_transcripts_refused(self):
        for response in ({}, {"text": "ok", "confidence": "not a number"}, {"text": 3, "confidence": 0.9}, {"text": "", "confidence": 1}):
            with self.subTest(response=response), self.assertRaises(SpeechError):
                self.speech(response).listen(threading.Event())

    def test_cancelled_transcript_discarded(self):
        cancelled = threading.Event()
        cancelled.set()
        self.assertEqual(self.speech({"text": "must not run", "confidence": 1}).listen(cancelled), "")

    def test_language_probe_does_not_capture(self):
        scripts = []

        def runner(script, cancelled, timeout):
            scripts.append(script)
            return '["en-US"]'

        self.assertEqual(WindowsSpeech(runner=runner).languages(), ["en-US"])
        self.assertNotIn("SetInputToDefaultAudioDevice", scripts[0])

    def test_provider_credentials_not_in_speech_environment(self):
        with patch.dict(os.environ, {"GEMINI_API_KEY": "test-value", "NVIDIA_API_KEY": "test-value", "SystemRoot": r"C:\Windows"}, clear=True):
            environment = _speech_environment()
        self.assertEqual({name.upper(): value for name, value in environment.items()}, {"SYSTEMROOT": r"C:\Windows"})


if __name__ == "__main__":
    unittest.main()
