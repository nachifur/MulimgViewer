"""Translate software-generated Win32 scrollbar tracking into canvas scrolling."""

import ctypes
from ctypes import wintypes

import wx


WM_HSCROLL = 0x0114
WM_NCDESTROY = 0x0082
SB_THUMBTRACK = 5
SUBCLASS_ID = 1
SOFTWARE_SCROLL_STEP_DIP = 64

_subclass_proc = ctypes.WINFUNCTYPE(
    ctypes.c_ssize_t, wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM,
    ctypes.c_size_t, ctypes.c_size_t,
)
_controls = ctypes.windll.comctl32
_controls.SetWindowSubclass.argtypes = (wintypes.HWND, _subclass_proc, ctypes.c_size_t, ctypes.c_size_t)
_controls.RemoveWindowSubclass.argtypes = (wintypes.HWND, _subclass_proc, ctypes.c_size_t)
_controls.DefSubclassProc.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
_controls.DefSubclassProc.restype = ctypes.c_ssize_t
_get_capture = ctypes.windll.user32.GetCapture
_get_capture.restype = wintypes.HWND


def bind_horizontal_scroll(viewport, scroll_to):
    @_subclass_proc
    def handle(hwnd, message, wparam, lparam, subclass_id, _data):
        if message == WM_HSCROLL and lparam == 0 and (wparam & 0xffff) == SB_THUMBTRACK:
            # wx reads the 32-bit system tracking position. A physical drag
            # has capture and sets it. Software scrolling can send only the
            # 16-bit position in the message, with no active system drag.
            if _get_capture() != hwnd:
                x, y = viewport.GetViewStart()
                target = (wparam >> 16) & 0xffff
                if viewport.GetScrollRange(wx.HORIZONTAL) > 65536:
                    # Recover the position nearest to the current origin when
                    # consecutive software events wrap the 16-bit field.
                    target += ((x - target + 32768) // 65536) * 65536
                # Drivers can request hundreds of pixels for one wheel event.
                # Limit this path to a short pan, in the same scroll units as x.
                pixels_per_unit = viewport.GetScrollPixelsPerUnit()[0]
                if pixels_per_unit > 0:
                    step = max(1, viewport.FromDIP(SOFTWARE_SCROLL_STEP_DIP) // pixels_per_unit)
                    target = min(x + step, max(x - step, target))
                scroll_to(max(0, target), y)
                return 0
        elif message == WM_NCDESTROY:
            _controls.RemoveWindowSubclass(hwnd, handle, subclass_id)
        return _controls.DefSubclassProc(hwnd, message, wparam, lparam)

    if _controls.SetWindowSubclass(viewport.GetHandle(), handle, SUBCLASS_ID, 0):
        # Keep the Python callback alive until the HWND is destroyed.
        viewport._horizontal_scroll_proc = handle
