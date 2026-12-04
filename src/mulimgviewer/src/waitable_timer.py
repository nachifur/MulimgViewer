"""Private high-resolution waitable timers on Windows."""
import ctypes
from ctypes import wintypes
import math


class WaitableTimer:
    """A private Windows timer. It changes no process or system timer resolution."""
    def __init__(self):
        kernel = ctypes.WinDLL('kernel32', use_last_error=True)

        def function(name, result, *args):
            fn = getattr(kernel, name)
            fn.argtypes = list(args)
            fn.restype = result
            return fn

        handle, word, boolean, pointer = wintypes.HANDLE, wintypes.DWORD, wintypes.BOOL, wintypes.LPVOID
        create = function('CreateWaitableTimerExW', handle, pointer, wintypes.LPCWSTR, word, word)
        event = function('CreateEventW', handle, pointer, boolean, boolean, wintypes.LPCWSTR)
        self.arm = function('SetWaitableTimer', boolean, handle, ctypes.POINTER(ctypes.c_longlong),
                            wintypes.LONG, pointer, pointer, boolean)
        self.cancel = function('CancelWaitableTimer', boolean, handle)
        self.signal = function('SetEvent', boolean, handle)
        self.wait = function('WaitForMultipleObjects', word, word, ctypes.POINTER(handle), boolean, word)
        self.close_handle = function('CloseHandle', boolean, handle)
        # CREATE_WAITABLE_TIMER_HIGH_RESOLUTION, SYNCHRONIZE | TIMER_MODIFY_STATE.
        self.timer = create(None, None, 2, 0x100002)
        if not self.timer:
            raise ctypes.WinError(ctypes.get_last_error())
        self.stop = event(None, True, False, None)
        if not self.stop:
            error = ctypes.WinError(ctypes.get_last_error())
            self.close_handle(self.timer)
            raise error
        self.handles = (handle * 2)(self.stop, self.timer)

    def release(self):
        for handle in self.handles:
            self.close_handle(handle)

    def wait_for(self, seconds):
        due = ctypes.c_longlong(-max(1, math.ceil(seconds * 10_000_000)))
        if not self.arm(self.timer, ctypes.byref(due), 0, None, None, False):
            return False
        return self.wait(2, self.handles, False, math.ceil(seconds * 1000) + 16) == 1
