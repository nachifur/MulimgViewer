"""Desktop menu shortcuts and their interaction with the active control."""
import wx


class MenuControlsMixin:
    def _handle_viewer_key(self, event):
        if (event.GetKeyCode() == wx.WXK_ESCAPE and event.GetModifiers() == wx.MOD_NONE
                and self.power_mode.HasFocus()):
            self._hide_power_tooltip()
        if self.start_flag and event.GetKeyCode() == wx.WXK_ESCAPE and event.GetModifiers() == wx.MOD_NONE:
            self._cancel_canvas_drag()
            return
        if self._handle_sidebar_shortcut(event):
            return
        if self.session.saving or self.session.playing:
            modifiers = wx.ACCEL_NORMAL
            if event.ControlDown() or event.CmdDown():
                modifiers |= wx.ACCEL_CTRL
            if event.AltDown():
                modifiers |= wx.ACCEL_ALT
            if event.ShiftDown():
                modifiers |= wx.ACCEL_SHIFT
            binding = self.hotkeys['pause_tasks']
            if not self._editor_keeps_shortcut(binding) and (modifiers, event.GetKeyCode()) == self.parse_hotkey(binding):
                self.pause_tasks(None)
                return
        if (event.GetKeyCode() == ord('S') and event.GetModifiers() == wx.MOD_SHIFT
                and not event.IsAutoRepeat()):
            if not self._editing_accelerators:
                self.accelerated_canvas = not self.accelerated_canvas
                return
        event.Skip()

    def pause_tasks(self,event):
        playing = self.session.playing
        self.client.command('pause')
        if playing:
            self._sync_page_presentation()
