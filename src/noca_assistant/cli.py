import argparse
import importlib.util
import json
from pathlib import Path
import queue
import sys
import threading

from .config import load_settings, load_key_environment


def main(argv=None):
    parser = argparse.ArgumentParser(description='Windows voice assistant with bounded app control.')
    parser.add_argument('--config', default='config.local.json')
    parser.add_argument('--env-file', default='.env')
    parser.add_argument('command', choices=['doctor', 'ui', 'demo', 'ask', 'check-config'])
    parser.add_argument('--text', default='Demonstrate the offline dry run')
    parser.add_argument('--app', default='notepad')
    parser.add_argument('--mode', choices=['dry-run', 'guide', 'background'], default='dry-run')
    args = parser.parse_args(argv)
    root = Path.cwd()
    config = Path(args.config)
    if not config.exists() and args.config == 'config.local.json':
        config = Path('config.example.json')
    try:
        settings = load_settings(config)
        keys = load_key_environment(settings, args.env_file)
        if args.command in {'doctor', 'check-config'}:
            report = {'configuration': 'valid', 'configured_key_count': len(keys),
                      'freefall_python': importlib.util.find_spec('freefall') is not None,
                      'native_client': (root / settings.native_client).is_file(),
                      'windows': sys.platform == 'win32'}
            print(json.dumps(report, indent=2))
            return 0
        from .runtime import run_task
        from .desktop import launch_ui
        from .desktop.controller import TaskRequest, TaskContext
        router = settings.router(keys)
        if args.command == 'ui':
            launch_ui(lambda request, context: run_task(root, settings, router, request, context))
        else:
            class ConsoleContext(TaskContext):
                def report(self, text):
                    print(text)
                def confirm(self, prompt):
                    return input(prompt + ' [y/N] ').strip().lower() == 'y'
            context = ConsoleContext(threading.Event(), queue.Queue())
            try:
                print(run_task(root, settings, router, TaskRequest(args.text, args.mode, args.app),
                               context, fake=args.command == 'demo'))
            except KeyboardInterrupt:
                context.cancelled.set()
                return 130
        return 0
    except (OSError, ValueError, TypeError, RuntimeError, KeyError) as exc:
        # Never echo malformed config, provider bodies or credentials.
        print(f'Unable to run ({type(exc).__name__}). Check configuration, keys and setup.', file=sys.stderr)
        return 1
