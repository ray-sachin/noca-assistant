"""Own the lifetime of the local planner, credential bridge and native client."""
from collections import deque
import json
import os
from pathlib import Path
import secrets
import socket
import subprocess
import sys
import threading
import time

from .engines.freefall import EngineError, FreefallEngine, _child_environment
from .proxy import ProviderBridge


def run_task(root, settings, router, request, context, *, fake=False, fake_model=None):
    """Run one task; fake uses synthetic desktop backends and an offline planner.

    Tests may set fake_model=False with fake=True to exercise the HTTP bridge
    using a synthetic router while still never capturing or acting on a desktop.
    """
    if fake_model is None:
        fake_model = fake
    if context.cancelled.is_set():
        return 'Cancelled before launch.'
    root = Path(root).resolve()
    client = (root / settings.native_client).resolve()
    if not client.is_file():
        raise RuntimeError("Native client missing. Run scripts/setup.ps1 first.")
    if not request.target_app:
        raise ValueError("Choose a target app, for example notepad.")
    if not fake and not context.confirm(
        f"Share the {request.target_app or 'selected'} app's screen and accessible text with "
        f"{settings.destinations()}? Mode: {request.mode}. Free-tier data policies apply."
    ):
        return "Sharing cancelled."
    owner = secrets.token_urlsafe(32)
    with socket.socket() as sock:
        sock.bind(('127.0.0.1', 0))
        port = sock.getsockname()[1]
    runtime = root / '.local' / 'runtime'
    runtime.mkdir(parents=True, exist_ok=True)
    config = runtime / 'freefall.toml'
    config.write_text(f'max_turns = {settings.max_turns}\nmax_seconds = {settings.max_seconds}\n'
                      f'max_tokens = {settings.max_tokens}\nlog_sessions = false\n'
                      f'data_dir = {json.dumps((runtime / "state").as_posix())}\n'
                      f'runs_dir = {json.dumps((runtime / "runs").as_posix())}\n'
                      'app_notes = false\n'
                      'confirmations = true\nrisk_check = "mutating"\n', encoding='utf-8')
    with ProviderBridge(router, cancel=context.cancelled, max_requests=settings.max_requests,
                        max_tokens=settings.max_tokens, on_route=context.report) as bridge:
        env = _child_environment(os.environ, owner)
        env['OPENAI_COMPATIBLE_API_KEY'] = bridge.token
        env['FREEFALL_OPENAI_COMPATIBLE_BASE_URL'] = bridge.base_url
        args = [sys.executable, '-u', '-m', 'freefall', 'serve', '--host', '127.0.0.1', '--port', str(port),
                '--provider', 'fake:demo' if fake_model else 'openai-compatible:noca-router',
                '--decider', 'local', '--stt', 'fake:', '--config', str(config), '--only-named-hosted']
        ready = threading.Event()
        diagnostics = deque(maxlen=20)
        proc = subprocess.Popen(args, cwd=runtime, env=env, stdout=subprocess.PIPE,
                                stderr=subprocess.STDOUT, text=True, encoding='utf-8', errors='replace',
                                creationflags=subprocess.CREATE_NO_WINDOW if os.name == 'nt' else 0)
        def drain():
            for line in proc.stdout:
                diagnostics.append(line[:2048].replace(owner, '[redacted]').replace(bridge.token, '[redacted]'))
                if 'brain listening on' in line:
                    ready.set()
        reader = threading.Thread(target=drain, name='freefall-brain-output', daemon=True)
        reader.start()
        try:
            deadline = time.monotonic() + 25
            while not ready.wait(.1):
                if context.cancelled.is_set():
                    return 'Cancelled before the planner started.'
                if proc.poll() is not None or time.monotonic() > deadline:
                    for line in tuple(diagnostics):
                        context.report('Planner: ' + line.rstrip())
                    raise RuntimeError('Planner failed to start. Check the installed Freefall dependencies.')
            context.report('Planner ready. Target app is bounded by Private mode.')
            engine = FreefallEngine(client, brain_url=f'ws://127.0.0.1:{port}/v1/session',
                                    seconds=settings.max_seconds, owner_token=owner)
            result = engine.run(request.text, request.target_app, mode=request.mode,
                                fake=fake, share_screen=not fake, cancel_event=context.cancelled,
                                on_event=context.report)
            if result.status in {'failed', 'timeout'}:
                for line in tuple(diagnostics):
                    context.report('Planner: ' + line.rstrip())
                context.report(result.message)
                raise EngineError(result.message)
            return result.message
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait(timeout=5)
            reader.join(timeout=1)
            if proc.stdout:
                proc.stdout.close()
