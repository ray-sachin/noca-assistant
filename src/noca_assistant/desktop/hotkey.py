"""An optional global talk shortcut, without monitoring keystroke contents."""

from __future__ import annotations

import sys
import threading


class TalkHotkey:
    """Ctrl+Shift+Space. Failure leaves the Talk button fully functional."""

    def __init__(self, callback):
        self.callback = callback
        self._ready = threading.Event()
        self._thread_id = None
        self._active = False
        self._thread = None

    def start(self) -> bool:
        if sys.platform != "win32":
            return False
        self._thread = threading.Thread(target=self._loop, name="noca-hotkey", daemon=True)
        self._thread.start()
        self._ready.wait(2.0)
        return self._active

    def _loop(self):
        import ctypes
        from ctypes import wintypes

        user32 = ctypes.WinDLL("user32", use_last_error=True)
        kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
        user32.RegisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int, wintypes.UINT, wintypes.UINT]
        user32.RegisterHotKey.restype = wintypes.BOOL
        user32.GetMessageW.argtypes = [ctypes.POINTER(wintypes.MSG), wintypes.HWND, wintypes.UINT, wintypes.UINT]
        user32.GetMessageW.restype = wintypes.BOOL
        user32.UnregisterHotKey.argtypes = [wintypes.HWND, ctypes.c_int]
        kernel32.GetCurrentThreadId.restype = wintypes.DWORD
        self._thread_id = kernel32.GetCurrentThreadId()
        self._active = bool(user32.RegisterHotKey(None, 1, 0x0002 | 0x0004 | 0x4000, 0x20))
        self._ready.set()
        if not self._active:
            return
        try:
            message = wintypes.MSG()
            while user32.GetMessageW(ctypes.byref(message), None, 0, 0) > 0:
                if message.message == 0x0312 and message.wParam == 1:
                    self.callback()
        finally:
            user32.UnregisterHotKey(None, 1)
            self._active = False

    def stop(self):
        if self._thread_id and sys.platform == "win32":
            import ctypes
            from ctypes import wintypes

            user32 = ctypes.WinDLL("user32", use_last_error=True)
            user32.PostThreadMessageW.argtypes = [wintypes.DWORD, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM]
            user32.PostThreadMessageW(self._thread_id, 0x0012, 0, 0)
            if self._thread:
                self._thread.join(0.5)
