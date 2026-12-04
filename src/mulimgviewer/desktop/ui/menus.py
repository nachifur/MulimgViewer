"""Desktop menu shortcuts and their interaction with the active control."""
import wx


class MenuControlsMixin:
    def toggle_canvas_acceleration(self, event=None):
        self.accelerated_canvas = not self.accelerated_canvas
        self.menu_accelerate_canvas.Check(self.accelerated_canvas)
        self.update_status_bar_for_current_page()

    def toggle_fullscreen(self, event=None):
        entering = not self.IsFullScreen()
        self._cancel_canvas_drag()
        if entering:
            self._maximized_before_fullscreen = self.IsMaximized()
        self.ShowFullScreen(entering, wx.FULLSCREEN_NOBORDER | wx.FULLSCREEN_NOCAPTION)
        self.menu_fullscreen.Check(self.IsFullScreen())

    def _handle_viewer_key(self, event):
        unmodified = event.GetModifiers() == wx.MOD_NONE
        escape = unmodified and event.GetKeyCode() == wx.WXK_ESCAPE
        if escape and self.power_mode.HasFocus():
            self._hide_power_tooltip()
        if self.start_flag and escape:
            self._cancel_canvas_drag()
            return
        if unmodified and event.GetKeyCode() == wx.WXK_F11:
            if not event.IsAutoRepeat():
                self.toggle_fullscreen()
            return
        if self._handle_sidebar_shortcut(event):
            return
        keys = event.GetModifiers()
        modifiers = wx.ACCEL_NORMAL
        if keys & (wx.MOD_CONTROL | wx.MOD_CMD):
            modifiers |= wx.ACCEL_CTRL
        if keys & wx.MOD_ALT:
            modifiers |= wx.ACCEL_ALT
        if keys & wx.MOD_SHIFT:
            modifiers |= wx.ACCEL_SHIFT
        shortcut = (modifiers, event.GetKeyCode())
        leave_fullscreen = escape and self.IsFullScreen()
        if self.session.playing or (self.session.saving and not (
                leave_fullscreen and self.session.export_state()['resumable'])):
            binding = self.hotkeys['pause_tasks']
            if not self._editor_keeps_shortcut(binding) and shortcut == self.parse_hotkey(binding):
                self.pause_tasks(None)
                return
        if leave_fullscreen:
            self.toggle_fullscreen()
            return
        binding = self.hotkeys['accelerate_canvas']
        if shortcut == self.parse_hotkey(binding) and not self._editor_keeps_shortcut(binding):
            if not event.IsAutoRepeat():
                self.toggle_canvas_acceleration()
            return
        event.Skip()

    def pause_tasks(self,event):
        playing = self.session.playing
        self.client.command('pause')
        if playing:
            self._sync_page_presentation()
