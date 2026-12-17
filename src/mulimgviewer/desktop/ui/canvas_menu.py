"""Desktop canvas menu actions and native menu spacing."""

import sys

import wx

from .canvas import TiledImageCanvas
from ...src.localization import CANVAS_MENU_LABELS, tr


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


class CanvasMenuMixin:
    def on_right_click(self, event):
        if isinstance(event, wx.ContextMenuEvent):
            viewport = self.scrolledWindow_img
            source = event.GetEventObject()
            while isinstance(source, wx.Window) and source is not viewport:
                source = source.GetParent()
            if source is not viewport:
                event.Skip()
                return
            position = event.GetPosition()
            stage = wx.Rect(viewport.ClientToScreen((0, 0)), viewport.GetClientSize())
            canvas = getattr(self, 'img_last', None)
            visible = wx.Rect()
            if canvas and self.session.canvas_has_geometry:
                visible = (canvas.visible_screen_rect() if isinstance(canvas, TiledImageCanvas) else
                           wx.Rect(canvas.ClientToScreen((0, 0)), canvas.GetClientSize()))
                visible.Intersect(stage)
            if position == wx.DefaultPosition:
                anchor = stage if visible.IsEmpty() else visible
                position = wx.Point(anchor.x + anchor.width // 2, anchor.y + anchor.height // 2)
            point = wx.Point(-1, -1)
            if visible.Contains(position):
                point = canvas.ScreenToClient(position)
                if isinstance(canvas, TiledImageCanvas):
                    point = canvas.image_point(point)
            self._show_canvas_menu(point.x, point.y, self.ScreenToClient(position))
        else:
            self._show_canvas_menu(*event.GetPosition(), self.ScreenToClient(wx.GetMousePosition()))

    def _show_canvas_menu(self, x, y, client_pos):
        press = self._press_canvas(x, y, tool='magnifier' if self.magnifier.Value else None, context=True)
        if press is None:
            return
        grid, slot, revision = press['grid'], press['slot'], press['revision']
        box_target = revision, press['selection_revision']
        # Right-click Menu
        menu = wx.Menu()
        refresh_id = wx.Window.NewControlId()
        menu.Append(refresh_id, tr(CANVAS_MENU_LABELS["refresh"]))
        menu.Bind(wx.EVT_MENU, self.refresh, id=refresh_id)

        prev_id = wx.Window.NewControlId()
        menu.Append(prev_id, tr(CANVAS_MENU_LABELS["previous"])).Enable(self.session.has_source)
        menu.Bind(wx.EVT_MENU, self.last_img, id=prev_id)

        next_id = wx.Window.NewControlId()
        menu.Append(next_id, tr(CANVAS_MENU_LABELS["next"])).Enable(self.session.has_source)
        menu.Bind(wx.EVT_MENU, self.next_img, id=next_id)

        can_save = self.session.export_feedback(tr)['can_press']
        save_single_id = wx.Window.NewControlId()
        menu.Append(save_single_id, tr(CANVAS_MENU_LABELS["save"])).Enable(can_save)
        menu.Bind(wx.EVT_MENU, self.save_img, id=save_single_id)

        if grid is not None:
            save_column_id = wx.Window.NewControlId()
            menu.Append(save_column_id, tr(CANVAS_MENU_LABELS["select"])).Enable(can_save)

            def save_selected_column(evt):
                from .save_controls import start_save
                start_save(self, evt, selection_only=True, selection=[revision, slot, grid])
            menu.Bind(wx.EVT_MENU, save_selected_column, id=save_column_id)

        if press['can_create_box']:
            new_box_id = wx.Window.NewControlId()
            menu.Append(new_box_id, tr(CANVAS_MENU_LABELS["create"]))

            def create_magnifier_box(evt):
                colour = tuple(self.colourPicker_draw.GetColour())
                self._present_context_box_edit('create', box_target, colour)
            menu.Bind(wx.EVT_MENU, create_magnifier_box, id=new_box_id)

        if press['boxes']:
            clear_all_id = wx.Window.NewControlId()
            menu.Append(clear_all_id, tr(CANVAS_MENU_LABELS["clear"]))
            menu.Bind(wx.EVT_MENU, lambda event: self._present_context_box_edit('clear', box_target), id=clear_all_id)

        if press['can_edit_box']:
            box_menu = wx.Menu()

            box_number = press['selected_box'] + 1
            move_box_id = wx.Window.NewControlId()
            move_label = tr(CANVAS_MENU_LABELS["move"]).format(box=box_number)
            box_menu.Append(move_box_id, move_label)

            def move_box_to_position(evt):
                self._present_context_box_edit('move', box_target)
            box_menu.Bind(wx.EVT_MENU, move_box_to_position, id=move_box_id)

            delete_box_id = wx.Window.NewControlId()
            delete_label = tr(CANVAS_MENU_LABELS["delete"]).format(box=box_number)
            box_menu.Append(delete_box_id, delete_label)

            def delete_specific_box(evt):
                self._present_context_box_edit('delete', box_target)
            box_menu.Bind(wx.EVT_MENU, delete_specific_box, id=delete_box_id)
            menu.AppendSubMenu(box_menu, tr(CANVAS_MENU_LABELS["box"]) + f" ({box_number})")

        if hasattr(self, 'rename_edit_txt'):
            new_title = self.rename_edit_txt.GetValue().strip()
            if new_title and grid is not None:
                target = revision, slot
                inject_title_id = wx.Window.NewControlId()
                display_title = new_title[:20] + "..." if len(new_title) > 20 else new_title
                menu.Append(inject_title_id, tr(CANVAS_MENU_LABELS["inject"]).format(title=display_title.replace("&", "&&")))
                def inject_title_directly(evt):
                    self.inject_new_title(new_title, target=target)
                menu.Bind(wx.EVT_MENU, inject_title_directly, id=inject_title_id)
        try:
            popup_canvas_menu(self, menu, client_pos)
        finally:
            menu.Destroy()

    def _present_context_box_edit(self, action, target, colour=None):
        revision, selection_revision = target
        try:
            result = self.session.edit_context_box(action, revision, colour, selection_revision=selection_revision)
        except ValueError as error:
            self._present_command_error(error)
            return
        self._present_box_edit(result)

    def inject_new_title(self, new_title, img_id=None, *, target=None):
        try:
            revision, slot = self.session.canvas_image_target(img_id) if target is None else target
            self.session.commit_canvas_image_edit('inject', slot, revision=revision, title=new_title)
        except (OSError, ValueError, TypeError) as error:
            self._present_command_error(error)
            return False
        self.show_img(submitted=True)
        self.update_status_bar_for_current_page()
        return True
