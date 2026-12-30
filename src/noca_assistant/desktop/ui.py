"""A compact, local Tk control window. It never persists task contents."""

from __future__ import annotations

import queue
import threading
import tkinter as tk
from tkinter import ttk

from .controller import TaskCoordinator, TaskRequest
from .hotkey import TalkHotkey
from .voice import SpeechError, WindowsSpeech


class DesktopWindow:
    def __init__(self, run_task, *, title="NOCA", speech=None):
        self.root = tk.Tk()
        self.root.title(title)
        self.root.geometry("700x530")
        self.root.minsize(560, 470)
        self.root.configure(bg="#101723")
        self.coordinator = TaskCoordinator(run_task)
        self.speech = speech if speech is not None else WindowsSpeech()
        self.voice_cancelled = threading.Event()
        self.voice_thread = None
        self.voice_events = queue.Queue()
        self.pending_confirmation = None
        self.closed = False
        self.mode = tk.StringVar(value="dry-run")
        self.target = tk.StringVar(value="notepad")
        self.auto_submit = tk.BooleanVar(value=False)
        self.status = tk.StringVar(value="Ready · microphone off")
        self._build(title)
        self.root.protocol("WM_DELETE_WINDOW", self.close)
        self.root.bind("<Escape>", lambda _: self.stop())
        self.root.bind("<Control-Return>", lambda _: self.submit())
        self.hotkey = TalkHotkey(lambda: self.voice_events.put(("talk", "")))
        if self.hotkey.start():
            self.talk_button.configure(text="Talk  ·  Ctrl+Shift+Space")
        self.root.after(60, self._poll)

    def _build(self, title):
        style = ttk.Style(self.root)
        style.theme_use("clam")
        style.configure("TFrame", background="#101723")
        style.configure("TLabel", background="#101723", foreground="#e4ecf7", font=("Segoe UI", 10))
        style.configure("Title.TLabel", font=("Segoe UI", 23, "bold"))
        style.configure("Hint.TLabel", foreground="#99abc3")
        style.configure("TButton", font=("Segoe UI", 10), padding=(12, 8))
        style.configure("TCheckbutton", background="#101723", foreground="#e4ecf7")
        frame = ttk.Frame(self.root, padding=22)
        frame.pack(fill="both", expand=True)
        ttk.Label(frame, text=title, style="Title.TLabel").pack(anchor="w")
        ttk.Label(frame, text="Tell your computer what to do.", style="Hint.TLabel").pack(anchor="w", pady=(2, 18))
        controls = ttk.Frame(frame)
        controls.pack(fill="x")
        ttk.Label(controls, text="Mode").pack(side="left")
        self.mode_box = ttk.Combobox(controls, textvariable=self.mode, values=("dry-run", "background", "guide"), state="readonly", width=13)
        self.mode_box.pack(side="left", padx=(8, 20))
        ttk.Label(controls, text="Share app").pack(side="left")
        self.target_entry = ttk.Entry(controls, textvariable=self.target, width=21)
        self.target_entry.pack(side="left", padx=8, fill="x", expand=True)
        ttk.Label(frame, text="Dry run plans only. Background acts inside the named app.", style="Hint.TLabel").pack(anchor="w", pady=(8, 12))
        self.input = tk.Text(frame, height=3, wrap="word", font=("Segoe UI", 12), bg="#1b293c", fg="#f3f6fa", insertbackground="white", relief="flat", padx=12, pady=10)
        self.input.pack(fill="x")
        self.input.focus_set()
        buttons = ttk.Frame(frame)
        buttons.pack(fill="x", pady=12)
        self.talk_button = ttk.Button(buttons, text="Talk", command=self.talk)
        self.talk_button.pack(side="left")
        self.run_button = ttk.Button(buttons, text="Run  ·  Ctrl+Enter", command=self.submit)
        self.run_button.pack(side="left", padx=8)
        ttk.Button(buttons, text="Stop", command=self.stop).pack(side="right")
        ttk.Checkbutton(frame, text="Run automatically after I speak", variable=self.auto_submit).pack(anchor="w")
        ttk.Label(frame, textvariable=self.status, wraplength=620).pack(anchor="w", pady=(16, 8))
        self.history = tk.Text(frame, height=6, state="disabled", wrap="word", bg="#0b111c", fg="#b9cce2", relief="flat", font=("Segoe UI", 10), padx=10, pady=10)
        self.history.pack(fill="both", expand=True)
        self.approval_frame = ttk.Frame(frame)
        self.approval_text = ttk.Label(self.approval_frame, text="", wraplength=600)
        self.approval_text.pack(anchor="w", pady=6)
        ttk.Button(self.approval_frame, text="Approve this step", command=lambda: self._approve(True)).pack(side="left")
        ttk.Button(self.approval_frame, text="Cancel this step", command=lambda: self._approve(False)).pack(side="left", padx=8)

    def _append(self, text):
        self.history.configure(state="normal")
        self.history.insert("end", str(text)[:4000] + "\n")
        # Keep only a small in-memory view; there is no session file.
        if int(self.history.index("end-1c").split(".")[0]) > 120:
            self.history.delete("1.0", "30.0")
        self.history.see("end")
        self.history.configure(state="disabled")

    def submit(self):
        if self.coordinator.busy or self._listening():
            self.status.set("A task or recording is already running. Stop it first.")
            return
        try:
            request = TaskRequest(self.input.get("1.0", "end"), self.mode.get(), self.target.get())
        except ValueError as exc:
            self.status.set(str(exc))
            return
        if self.coordinator.start(request):
            self.run_button.configure(state="disabled")
            self.talk_button.configure(state="disabled")

    def _listening(self):
        return self.voice_thread is not None and self.voice_thread.is_alive()

    def talk(self):
        if self.coordinator.busy:
            self.status.set("Stop the current task before starting another recording.")
            return
        if self._listening():
            self.voice_cancelled.set()
            return
        self.voice_cancelled = threading.Event()
        cancelled = self.voice_cancelled
        self.status.set("Listening locally… say one short task. Stop cancels.")
        self.run_button.configure(state="disabled")

        def listen():
            try:
                text = self.speech.listen(cancelled)
                self.voice_events.put(("transcript", text if not cancelled.is_set() else ""))
            except SpeechError as exc:
                self.voice_events.put(("error", str(exc)))
            except Exception:
                self.voice_events.put(("error", "Speech failed. Type the task or check Windows speech settings."))

        self.voice_thread = threading.Thread(target=listen, name="noca-speech", daemon=True)
        self.voice_thread.start()

    def stop(self):
        self.coordinator.stop()
        self.voice_cancelled.set()
        self._approve(False)
        self.status.set("Stopping…" if self.coordinator.busy or self._listening() else "Stopped · microphone off")

    def _approve(self, value):
        if self.pending_confirmation is not None:
            self.pending_confirmation.respond(value)
            self.pending_confirmation = None
        self.approval_frame.pack_forget()

    def _poll(self):
        if self.closed:
            return
        while True:
            try:
                event = self.coordinator.events.get_nowait()
            except queue.Empty:
                break
            if event.kind == "confirm":
                self._approve(False)
                if not self.coordinator.cancelled.is_set():
                    self.pending_confirmation = event.confirmation
                    self.approval_text.configure(text=event.confirmation.prompt)
                    self.approval_frame.pack(fill="x", pady=8)
                    self.status.set("Waiting for your approval")
                else:
                    event.confirmation.respond(False)
            else:
                self.status.set(event.text)
                self._append(event.text)
                if event.kind in {"done", "error"}:
                    self._approve(False)
                    self.run_button.configure(state="normal")
                    self.talk_button.configure(state="normal")
        while True:
            try:
                kind, text = self.voice_events.get_nowait()
            except queue.Empty:
                break
            if kind == "talk":
                self.talk()
            elif kind == "error":
                self.status.set(text)
                self.run_button.configure(state="normal")
            elif kind == "transcript":
                self.run_button.configure(state="normal")
                if text and not self.voice_cancelled.is_set():
                    self.input.delete("1.0", "end")
                    self.input.insert("1.0", text)
                    self.status.set("Heard you · microphone off")
                    if self.auto_submit.get():
                        self.root.after(100, self._submit_voice)
                else:
                    self.status.set("Stopped · microphone off")
        self.root.after(60, self._poll)

    def _submit_voice(self):
        if not self.closed and not self.voice_cancelled.is_set():
            self.submit()

    def run(self):
        self.root.mainloop()

    def close(self):
        self.closed = True
        self.stop()
        self.hotkey.stop()
        self.coordinator.join(0.5)
        if self.voice_thread:
            self.voice_thread.join(0.5)
        self.root.destroy()
