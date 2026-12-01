"""Display the canvas context menu with compact native spacing."""

import sys


def popup_canvas_menu(window, menu, position):
    if sys.platform != 'win32':
        return window.PopupMenu(menu, position)

    import ctypes
    from ctypes import wintypes

    class MenuInfo(ctypes.Structure):
        _fields_ = [
            ('size', wintypes.DWORD),
            ('mask', wintypes.DWORD),
            ('style', wintypes.DWORD),
            ('max_height', wintypes.UINT),
            ('background', wintypes.HBRUSH),
            ('help_id', wintypes.DWORD),
            ('data', ctypes.c_size_t),
        ]

    wm_init_menu_popup = 0x0117
    mim_style = 0x10
    mim_apply_to_submenus = 0x80000000
    mns_nocheck = 0x80000000

    user32 = ctypes.WinDLL('user32')
    controls = ctypes.WinDLL('comctl32')
    menu_info_args = (wintypes.HMENU, ctypes.POINTER(MenuInfo))
    user32.GetMenuInfo.argtypes = user32.SetMenuInfo.argtypes = menu_info_args
    user32.GetMenuInfo.restype = user32.SetMenuInfo.restype = wintypes.BOOL

    message_args = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
    window_proc = ctypes.WINFUNCTYPE(ctypes.c_ssize_t, *message_args, ctypes.c_size_t, ctypes.c_size_t)
    controls.DefSubclassProc.argtypes = message_args
    controls.DefSubclassProc.restype = ctypes.c_ssize_t
    controls.SetWindowSubclass.argtypes = (wintypes.HWND, window_proc, ctypes.c_size_t, ctypes.c_size_t)
    controls.RemoveWindowSubclass.argtypes = (wintypes.HWND, window_proc, ctypes.c_size_t)
    controls.SetWindowSubclass.restype = controls.RemoveWindowSubclass.restype = wintypes.BOOL

    styled = False

    @window_proc
    def compact_popup(hwnd, message, wparam, lparam, _subclass, _data):
        nonlocal styled
        if not styled and message == wm_init_menu_popup and not (lparam >> 16):
            styled = True
            info = MenuInfo(size=ctypes.sizeof(MenuInfo), mask=mim_style)
            if user32.GetMenuInfo(wparam, ctypes.byref(info)):
                info.mask |= mim_apply_to_submenus
                info.style |= mns_nocheck
                user32.SetMenuInfo(wparam, ctypes.byref(info))
        return controls.DefSubclassProc(hwnd, message, wparam, lparam)

    hwnd = window.GetHandle()
    attached = controls.SetWindowSubclass(hwnd, compact_popup, 0, 0)
    try:
        return window.PopupMenu(menu, position)
    finally:
        if attached:
            controls.RemoveWindowSubclass(hwnd, compact_popup, 0)
