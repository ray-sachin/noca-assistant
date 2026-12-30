"""Run the official Windows client without changing its safety gate."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import os
from pathlib import Path
import queue
import re
import shutil
import subprocess
import threading
import time
from typing import Callable, Mapping
from urllib.parse import urlsplit


class EngineError(RuntimeError):
    """An operator-safe adapter error; never includes provider credentials."""


@dataclass(frozen=True)
class EngineResult:
    status: str
    message: str
    output: str = field(default="", repr=False)
    returncode: int | None = None


def _brain_url(value: str) -> str:
    try:
        parsed = urlsplit(value)
        port = parsed.port
    except ValueError:
        raise EngineError("Invalid Freefall brain address.") from None
    if (parsed.scheme != "ws" or parsed.hostname not in {"127.0.0.1", "::1"}
            or not port or parsed.username or parsed.password
            or parsed.query or parsed.fragment or parsed.path != "/v1/session"):
        raise EngineError("Freefall brain must use a literal loopback ws:// address and /v1/session.")
    return value


def _child_environment(source: Mapping[str, str], owner_token: str | None) -> dict[str, str]:
    # The desktop executor does not need provider credentials. Keep only OS
    # runtime variables and an optional per-launch brain ownership token.
    allowed = {"systemroot", "windir", "path", "pathext", "temp", "tmp", "userprofile",
               "appdata", "localappdata", "programdata", "programfiles", "programfiles(x86)",
               "commonprogramfiles", "homedrive", "homepath", "home", "lang", "lc_all"}
    env = {key: value for key, value in source.items() if key.lower() in allowed}
    if owner_token:
        env["FREEFALL_OWNER_TOKEN"] = owner_token
    return env


class FreefallEngine:
    """One bounded Freefall task at a time, with upstream Private mode required.

    The caller must disclose every provider behind its brain/proxy and obtain
    consent before setting share_screen=True. Dry-run still shares observations.
    Upstream headless confirmations remain denied; this adapter does not bypass
    that limitation. Task text is passed as one process argument, never a shell.
    """

    def __init__(self, executable: str | Path = "freefall-windows", *,
                 brain_url: str = "ws://127.0.0.1:8765/v1/session",
                 seconds: int = 120, owner_token: str | None = None,
                 environ: Mapping[str, str] | None = None) -> None:
        self.executable = str(executable)
        self.brain_url = _brain_url(brain_url)
        if isinstance(seconds, bool) or not isinstance(seconds, int) or not 1 <= seconds <= 600:
            raise EngineError("Task budget must be 1–600 seconds.")
        self.seconds = seconds
        self._owner_token = owner_token
        self._environ = dict(os.environ if environ is None else environ)
        self._lock = threading.Lock()

    def available(self) -> bool:
        return self._resolve() is not None

    def _resolve(self) -> str | None:
        candidate = Path(self.executable)
        if candidate.is_absolute():
            return str(candidate) if candidate.is_file() else None
        return shutil.which(self.executable)

    def command(self, task: str, private_app: str | None, *, mode: str = "dry-run",
                share_screen: bool = False, fake: bool = False) -> list[str]:
        if mode not in {"dry-run", "guide", "background"}:
            raise EngineError("Supported modes are dry-run, guide and background; Drive is not available.")
        if not isinstance(task, str) or not task.strip() or len(task) > 16000 or "\x00" in task:
            raise EngineError("Enter a nonempty task of at most 16000 characters.")
        if not private_app or not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9_. -]{0,127}", private_app):
            raise EngineError("Choose a target application executable name before running.")
        if private_app.lower().removesuffix(".exe") in {"windowsterminal", "applicationframehost"}:
            raise EngineError("This shared window host cannot safely identify one target application.")
        if not fake and not share_screen:
            raise EngineError("Screen and accessibility sharing require explicit provider consent, including dry-run.")
        args = [self.executable, "--brain", self.brain_url, "--mode", mode,
                "--private", private_app, "--seconds", str(self.seconds), "--text", task]
        if fake:
            args.append("--fake")
        else:
            args.append("--yes")  # only after the caller's explicit recipient disclosure
        return args

    def run(self, task: str, private_app: str | None, *, mode: str = "dry-run",
            share_screen: bool = False, fake: bool = False,
            cancel_event: threading.Event | None = None,
            on_event: Callable[[str], None] | None = None) -> EngineResult:
        args = self.command(task, private_app, mode=mode, share_screen=share_screen, fake=fake)
        if cancel_event is not None and cancel_event.is_set():
            return EngineResult("cancelled", "Cancelled before launch.")
        resolved = self._resolve()
        if not resolved:
            raise EngineError("Freefall Windows client is not installed; run the documented upstream setup.")
        if os.name == "nt" and Path(resolved).suffix.lower() != ".exe":
            raise EngineError("The Freefall client must be a native .exe, not a shell script.")
        args[0] = resolved
        if not self._lock.acquire(blocking=False):
            raise EngineError("A Freefall task is already running.")
        proc = None
        try:
            env = _child_environment(self._environ, self._owner_token)
            if self._owner_token:
                # Upstream accepts an inherited ownership token only when its
                # separately supplied brain URL exactly matches --brain.
                env["FREEFALL_OWNER_BRAIN"] = self.brain_url
            flags = subprocess.CREATE_NO_WINDOW if os.name == "nt" else 0
            proc = subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE,
                                    stderr=subprocess.STDOUT, text=True, encoding="utf-8",
                                    errors="replace", env=env, shell=False, creationflags=flags)
            pending: queue.Queue[str | None] = queue.Queue(maxsize=1024)
            assert proc.stdout is not None

            def read_output() -> None:
                try:
                    while True:
                        chunk = proc.stdout.readline(4096)
                        if not chunk:
                            break
                        try:
                            pending.put_nowait(chunk)
                        except queue.Full:
                            pass  # diagnostics are bounded; never block input cancellation
                finally:
                    try:
                        pending.put_nowait(None)
                    except queue.Full:
                        pass

            reader = threading.Thread(target=read_output, name="freefall-output", daemon=True)
            reader.start()
            deadline = time.monotonic() + self.seconds + 15
            output: list[str] = []
            output_size = 0
            status: str | None = None
            while True:
                if cancel_event is not None and cancel_event.is_set():
                    status = "cancelled"
                    break
                if time.monotonic() >= deadline:
                    status = "timeout"
                    break
                try:
                    line = pending.get(timeout=0.05)
                except queue.Empty:
                    if proc.poll() is not None and not reader.is_alive():
                        break
                    continue
                if line is None:
                    if proc.poll() is not None:
                        break
                    continue
                safe = self._redact(line)
                if output_size < 65536:
                    safe = safe[:65536 - output_size]
                    output.append(safe)
                    output_size += len(safe)
                    if on_event:
                        on_event(safe.rstrip())
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=3)
            reader.join(timeout=1)
            text = "".join(output)
            if status == "cancelled":
                return EngineResult(status, "Stopped. Earlier application changes may remain.", text, proc.returncode)
            if status == "timeout":
                return EngineResult(status, "Task budget expired. Inspect the target before retrying.", text, proc.returncode)
            if proc.returncode != 0:
                return EngineResult("failed", "Freefall did not complete the task; inspect the local activity output.", text, proc.returncode)
            # The upstream returns zero both for completion and double-Escape.
            return EngineResult("finished", "Freefall run ended. Review the result in the target application.", text, proc.returncode)
        except OSError:
            raise EngineError("Unable to launch the Freefall client. Check its installation and permissions.") from None
        finally:
            if proc is not None:
                if proc.poll() is None:
                    proc.kill()
                    proc.wait(timeout=3)
                if proc.stdout:
                    proc.stdout.close()
            self._lock.release()

    async def arun(self, *args, **kwargs) -> EngineResult:
        cancel = kwargs.setdefault("cancel_event", threading.Event())
        try:
            return await asyncio.to_thread(self.run, *args, **kwargs)
        except asyncio.CancelledError:
            cancel.set()
            raise

    def _redact(self, text: str) -> str:
        secrets = [value for name, value in self._environ.items()
                   if len(value) >= 8 and re.search(r"KEY|TOKEN|SECRET|PASSWORD", name, re.I)]
        if self._owner_token:
            secrets.append(self._owner_token)
        for value in sorted(secrets, key=len, reverse=True):
            text = text.replace(value, "[redacted]")
        return text
