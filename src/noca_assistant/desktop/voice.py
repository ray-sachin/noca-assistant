"""Opt-in offline dictation using Windows' installed System.Speech recognizer.

Only the fixed script is sent to PowerShell. It records no audio files and
inherits no provider credentials. No microphone is opened during detection.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path


_COMMON = """
$ErrorActionPreference = 'Stop'
[Console]::OutputEncoding = New-Object System.Text.UTF8Encoding($false)
Add-Type -AssemblyName System.Speech
"""
_PROBE = _COMMON + """
$names = @([System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers() | ForEach-Object { $_.Culture.Name })
ConvertTo-Json -InputObject $names -Compress
"""
_LISTEN = _COMMON + """
$engine = $null
try {
    $recognizers = @([System.Speech.Recognition.SpeechRecognitionEngine]::InstalledRecognizers())
    if ($recognizers.Count -eq 0) { throw 'No recognizer installed' }
    $engine = [System.Speech.Recognition.SpeechRecognitionEngine]::new($recognizers[0])
    $engine.LoadGrammar((New-Object System.Speech.Recognition.DictationGrammar))
    $engine.InitialSilenceTimeout = [TimeSpan]::FromSeconds(6)
    $engine.EndSilenceTimeout = [TimeSpan]::FromMilliseconds(700)
    $engine.BabbleTimeout = [TimeSpan]::FromSeconds(12)
    $engine.SetInputToDefaultAudioDevice()
    $result = $engine.Recognize([TimeSpan]::FromSeconds(15))
    if ($null -eq $result) { @{ text = ''; confidence = 0 } | ConvertTo-Json -Compress }
    else { @{ text = $result.Text; confidence = $result.Confidence } | ConvertTo-Json -Compress }
} finally {
    if ($null -ne $engine) { $engine.Dispose() }
}
"""


class SpeechError(RuntimeError):
    pass


def powershell_path() -> Path:
    root = os.environ.get("SystemRoot", r"C:\Windows")
    return Path(root) / "System32" / "WindowsPowerShell" / "v1.0" / "powershell.exe"


def _speech_environment() -> dict[str, str]:
    names = {"SYSTEMROOT", "WINDIR", "TEMP", "TMP", "USERPROFILE", "APPDATA", "LOCALAPPDATA", "PROGRAMDATA", "COMSPEC"}
    return {name: value for name, value in os.environ.items() if name.upper() in names}


def _run_script(script: str, cancelled: threading.Event, timeout: float) -> str:
    if sys.platform != "win32":
        raise SpeechError("Windows speech is available only on Windows. Type a task instead.")
    if cancelled.is_set():
        return ""
    exe = powershell_path()
    if not exe.is_file():
        raise SpeechError("Windows PowerShell is unavailable. Type a task instead.")
    try:
        process = subprocess.Popen(
            [str(exe), "-NoLogo", "-NoProfile", "-NonInteractive", "-Command", script],
            stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE,
            text=True, encoding="utf-8", errors="replace", env=_speech_environment(),
            creationflags=getattr(subprocess, "CREATE_NO_WINDOW", 0),
        )
    except OSError:
        raise SpeechError("Could not start Windows speech. Type a task instead.") from None
    deadline = time.monotonic() + timeout
    try:
        while True:
            if cancelled.is_set():
                process.kill()
                process.communicate()
                return ""
            try:
                output, _ = process.communicate(timeout=0.1)
                break
            except subprocess.TimeoutExpired:
                if time.monotonic() >= deadline:
                    process.kill()
                    process.communicate()
                    raise SpeechError("Listening timed out. Try a short sentence or type the task.") from None
        if process.returncode:
            raise SpeechError("Windows speech is unavailable. Install a speech language in Windows Settings and allow microphone access, then retry.")
        return output.lstrip("\ufeff").strip()
    finally:
        if process.poll() is None:
            process.kill()
            process.communicate()


class WindowsSpeech:
    """One utterance per explicit invocation; no ambient listening."""

    def __init__(self, *, runner=_run_script, confidence_threshold=0.35):
        self._runner = runner
        self.confidence_threshold = confidence_threshold

    def languages(self) -> list[str]:
        try:
            result = json.loads(self._runner(_PROBE, threading.Event(), 10.0))
        except (ValueError, TypeError):
            raise SpeechError("Could not read installed Windows speech languages.") from None
        if isinstance(result, list) and all(isinstance(item, str) for item in result):
            return result
        raise SpeechError("Could not read installed Windows speech languages.")

    def listen(self, cancelled: threading.Event) -> str:
        output = self._runner(_LISTEN, cancelled, 22.0)
        if cancelled.is_set() or not output:
            return ""
        try:
            result = json.loads(output)
            text = result["text"]
            confidence = float(result["confidence"])
            if not isinstance(text, str) or not 0 <= confidence <= 1 or len(text) > 8000:
                raise ValueError
        except (ValueError, KeyError, TypeError):
            raise SpeechError("Windows speech returned an unreadable response. Try again.") from None
        if not text.strip():
            raise SpeechError("No speech detected. Check the microphone and try again.")
        if confidence < self.confidence_threshold:
            raise SpeechError("I could not hear that clearly. Try again or type the task.")
        return text.strip()
