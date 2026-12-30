"""Thread-safe task coordination without a GUI dependency."""

from __future__ import annotations

import queue
import re
import threading
import time
from dataclasses import dataclass, field
from typing import Callable


@dataclass(frozen=True)
class TaskRequest:
    text: str
    mode: str = "dry-run"
    target_app: str = ""

    def __post_init__(self):
        text = self.text.strip()
        target = self.target_app.strip()
        if not text or len(text) > 8000 or "\x00" in text:
            raise ValueError("Enter a task between 1 and 8,000 characters.")
        if self.mode not in {"dry-run", "background", "guide"}:
            raise ValueError("Choose Dry run, Background or Guide mode.")
        if target and not re.fullmatch(r"[A-Za-z0-9_][A-Za-z0-9_.-]{0,79}", target):
            raise ValueError("Target app must be its executable name, for example notepad.")
        if self.mode == "background" and not target:
            raise ValueError("Background mode requires a target app.")
        object.__setattr__(self, "text", text)
        object.__setattr__(self, "target_app", target)


@dataclass
class Confirmation:
    prompt: str
    ready: threading.Event = field(default_factory=threading.Event)
    approved: bool = False

    def respond(self, approved: bool):
        if not self.ready.is_set():
            self.approved = bool(approved)
            self.ready.set()


@dataclass(frozen=True)
class TaskEvent:
    kind: str
    text: str = ""
    confirmation: Confirmation | None = None


class TaskContext:
    """Cooperative cancellation and explicit, single-use confirmation."""

    def __init__(self, cancelled: threading.Event, events: queue.Queue, *, confirm_timeout=300.0):
        self.cancelled = cancelled
        self._events = events
        self._confirm_timeout = confirm_timeout

    def report(self, text: str):
        if not self.cancelled.is_set():
            self._events.put(TaskEvent("status", str(text)[:4000]))

    def confirm(self, prompt: str) -> bool:
        if self.cancelled.is_set():
            return False
        confirmation = Confirmation(str(prompt)[:4000])
        self._events.put(TaskEvent("confirm", confirmation=confirmation))
        deadline = time.monotonic() + self._confirm_timeout
        while not confirmation.ready.wait(0.05):
            if self.cancelled.is_set() or time.monotonic() >= deadline:
                confirmation.respond(False)
                return False
        return confirmation.approved and not self.cancelled.is_set()


class TaskCoordinator:
    """Only one run at a time; callbacks must honor context.cancelled."""

    def __init__(self, run_task: Callable[[TaskRequest, TaskContext], str]):
        self.run_task = run_task
        self.events: queue.Queue[TaskEvent] = queue.Queue()
        self.cancelled = threading.Event()
        self._thread: threading.Thread | None = None
        self._lock = threading.Lock()

    @property
    def busy(self) -> bool:
        return self._thread is not None and self._thread.is_alive()

    def start(self, request: TaskRequest) -> bool:
        with self._lock:
            if self.busy:
                return False
            self.cancelled = threading.Event()
            context = TaskContext(self.cancelled, self.events)

            def work():
                self.events.put(TaskEvent("started", "Working…"))
                try:
                    result = self.run_task(request, context)
                    self.events.put(TaskEvent("done", "Stopped." if context.cancelled.is_set() else str(result or "Task finished.")))
                except Exception:
                    # Provider and OS exception bodies can contain private data.
                    # The callback should report a safe, actionable message first.
                    self.events.put(TaskEvent("error", "Task failed. Check the local setup and selected provider."))

            self._thread = threading.Thread(target=work, name="noca-task", daemon=True)
            self._thread.start()
            return True

    def stop(self):
        self.cancelled.set()

    def join(self, timeout: float = 1.0):
        if self._thread is not None:
            self._thread.join(timeout)
