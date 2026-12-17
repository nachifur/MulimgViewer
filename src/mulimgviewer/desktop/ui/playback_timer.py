"""One-shot desktop playback deadlines. All application callbacks run on the GUI thread."""
import ctypes
import math
import os
import threading
from time import perf_counter

import wx

from ...src.waitable_timer import WaitableTimer as _WaitableTimer


class _PlaybackTimer:
    def __init__(self, owner, callback, fallback, native):
        self.callback = callback
        self.fallback = fallback
        self.native = native
        self.lock = threading.Lock()
        self.generation = 0
        self.deadline = None
        self.worker = None
        self.closed = False

        owner_id = owner.GetId()
        def destroy(event):
            # wxMSW can wrap the dying C++ window in a different Python object.
            if event.GetId() == owner_id:
                self._close()
            event.Skip()
        owner.Bind(wx.EVT_WINDOW_DESTROY, destroy)

    def Start(self, milliseconds, oneShot=True):
        with self.lock:
            if self.closed:
                return False
            self.generation += 1
            if self.native is not None:
                milliseconds = max(1, milliseconds)
                self.deadline = perf_counter() + milliseconds / 1000
                due = ctypes.c_longlong(-math.ceil(milliseconds * 10000))
                if self.native.arm(self.native.timer, ctypes.byref(due), 0, None, None, False):
                    if self.worker is None:
                        self.worker = threading.Thread(target=self._wait, args=(self.native,),
                                                       name='playback-deadline', daemon=True)
                        self.worker.start()
                    return True
                self._release_native()
            self.deadline = None
        return self.fallback.Start(math.ceil(milliseconds), oneShot=oneShot)

    def Stop(self):
        with self.lock:
            self.generation += 1
            self.deadline = None
            if self.native is not None:
                self.native.cancel(self.native.timer)
        self.fallback.Stop()

    def IsRunning(self):
        with self.lock:
            return self.deadline is not None or self.fallback.IsRunning()

    def _release_native(self):
        native = self.native
        self.native = None
        if native is not None:
            if self.worker is None:
                native.release()
            else:
                native.signal(native.stop)  # The waiter owns the handles until it exits.

    def _close(self):
        self.Stop()
        with self.lock:
            self.closed = True
            self._release_native()

    def _wait(self, native):
        try:
            while True:
                result = native.wait(2, native.handles, False, 0xffffffff)
                with self.lock:
                    if self.native is not native or result == 0:
                        return
                    if result != 1:
                        self.native = None
                    if self.deadline is None:
                        if result != 1:
                            return
                        continue
                    generation = self.generation
                wx.CallAfter(self._deliver, generation)
                if result != 1:
                    return  # Active page completes on the wx fallback.
        finally:
            native.release()

    def _deliver(self, generation):
        with self.lock:
            if self.closed or self.generation != generation or self.deadline is None:
                return
            remaining = self.deadline - perf_counter()
            if remaining <= 0:
                self.deadline = None
        if remaining > 0:
            # A stale native wake can race a re-arm. The current generation
            # still gets a new one-shot wait; never advance a page early.
            self.Start(max(1, remaining * 1000))
        else:
            self.callback(None)


def playback_timer(owner, callback):
    fallback = wx.Timer(owner)
    owner.Bind(wx.EVT_TIMER, callback, fallback)
    if os.name == 'nt':
        try:
            native = _WaitableTimer()
        except (AttributeError, OSError):
            pass
        else:
            return _PlaybackTimer(owner, callback, fallback, native)
    return fallback
