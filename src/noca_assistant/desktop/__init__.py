"""Small Windows control surface; importing it never opens the microphone."""

from .controller import TaskContext, TaskCoordinator, TaskEvent, TaskRequest
from .voice import SpeechError, WindowsSpeech


def launch_ui(run_task, *, title="NOCA", speech=None):
    """Launch on the main thread; run_task(request, context) runs in a worker."""
    from .ui import DesktopWindow

    DesktopWindow(run_task, title=title, speech=speech).run()


__all__ = [
    "TaskContext", "TaskCoordinator", "TaskEvent", "TaskRequest",
    "SpeechError", "WindowsSpeech", "launch_ui",
]
