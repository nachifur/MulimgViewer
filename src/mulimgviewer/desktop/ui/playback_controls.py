"""Image and video navigation, plus timed video playback controls."""
import math
import wx
from wx.lib.wordwrap import wordwrap

POWER_TOOLTIP_REFRESH_MS = 350

# Shared navigation controls
class NavigationMixin:
    def _sync_navigation_availability(self):
        enabled = self.session.has_source
        if enabled == getattr(self, '_navigation_available', None):
            return
        self._navigation_available = enabled
        for control in (self.left_arrow_button, self.right_arrow_button, self.play,
                        self.slider_value, self.slider_img, self.menu_last, self.menu_next):
            control.Enable(enabled)

    def _note_page_edit(self, event):
        self._page_text_edited = True
        self._page_edit_version += 1
        event.Skip()

    def _present_page_text(self, page):
        self._page_text_edited = False
        self.slider_value.ChangeValue(str(page))

    def _seek_display_page(self, value):
        if not self.session.has_source:
            return
        page = self.client.command('seek', page=value)['page']
        self._page_edit_version += 1
        _, total = self.session.navigation_state()
        self._present_page_text(page)
        self.slider_img.SetRange(1, total)
        self.slider_img.SetValue(page)
        self._set_page_total_label(total)
        self.show_img(preserve_text_value=True, submitted=True)

    def skip_to_n_img(self, event):
        self._seek_display_page(self.slider_img.GetValue())

    def slider_value_change(self, event, value=None):
        self._seek_display_page(self.slider_value.GetValue() if value is None else value)

    def _jump_to_index_row(self, view, index, context):
        try:
            submitted = self.client.jump_to_index_row(view, index, context)
        except ValueError:
            return False
        self._page_edit_version += 1
        page_number, _ = self.session.navigation_state()
        self._present_page_text(page_number)
        if submitted:
            self.show_img(submitted=True)
        else:
            self.update_status_bar_for_current_page()
        return True


class PerformanceTooltip(wx.PopupWindow):
    def __init__(self, target):
        super().__init__(target, wx.BORDER_SIMPLE)
        self.target = target
        # Native StaticText repaints the unwrapped value and resizes itself
        # before Wrap/Fit can restore the final geometry on Windows.
        self.label = wx.Control(self, style=wx.BORDER_NONE)
        self.label.SetCanFocus(False)
        self.label.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        self.label.Bind(wx.EVT_PAINT, self._paint)
        self._layout_key = None
        self.SetBackgroundColour(wx.SystemSettings.GetColour(wx.SYS_COLOUR_INFOBK))
        self.label.SetForegroundColour(wx.SystemSettings.GetColour(wx.SYS_COLOUR_INFOTEXT))

    def _paint(self, event):
        dc = wx.AutoBufferedPaintDC(self.label)
        dc.SetBackground(wx.Brush(self.GetBackgroundColour()))
        dc.Clear()
        dc.SetFont(self.label.GetFont())
        dc.SetTextForeground(self.label.GetForegroundColour())
        padding = self.FromDIP(8)
        dc.DrawLabel(self.label.GetLabel(), self.label.GetClientRect().Deflate(padding))

    def present(self, text):
        anchor = self.target.GetScreenRect()
        monitor = wx.Display.GetFromWindow(self.target)
        work_area = wx.Display(max(0, monitor)).GetClientArea()
        padding = self.FromDIP(8)
        wrap_width = max(1, min(self.FromDIP(420), work_area.width - 2 * padding - self.FromDIP(4)))
        key = (text, wrap_width, padding)
        if self._layout_key != key or not self.IsShown():
            self._layout_key = key
            dc = wx.ClientDC(self.label)
            dc.SetFont(self.label.GetFont())
            wrapped = wordwrap(text, wrap_width, dc)
            height = dc.GetMultiLineTextExtent(wrapped)[1] + 2 * padding
            # Keep the footprint stable as numbers gain or lose digits. Allow
            # a longer translation or an extra status line to grow the popup.
            if self.IsShown():
                height = max(height, self.GetClientSize().height)
            size = (wrap_width + 2 * padding, height)
            if self.GetClientSize() != size:
                self.SetClientSize(size)
                self.label.SetSize(self.GetClientSize())
            self.label.SetLabel(wrapped)
            self.label.Refresh(eraseBackground=False)
        width, height = self.GetSize()
        x = max(work_area.x, min(anchor.x, work_area.GetRight() - width + 1))
        y = anchor.GetBottom() + 1
        if y + height > work_area.GetBottom() + 1:
            y = max(work_area.y, anchor.y - height)
        if self.GetPosition() != (x, y):
            self.Move((x, y))
        if not self.IsShown():
            self.Show()


# Video playback and display
class VideoPlaybackMixin:
    """GUI-thread playback, video mode transitions and asynchronous display callbacks.

    The concrete viewer supplies controls, image navigation and resource policy.
    Workers and disk-cache ownership remain in VideoManager.
    """

    def on_enable_video_mode(self, event):
        video = self.video_mode.GetValue()
        if self.session.select_input_video_mode(video):
            self._refresh_power_tooltip()
        self._sync_save_controls()
        self.update_status_bar_for_current_page()

    def playback_interval_changed(self, seconds, reschedule):
        if not wx.IsMainThread():
            wx.CallAfter(self.playback_interval_changed, seconds, reschedule)
            return
        if getattr(self, '_is_closing', False):
            return
        if not self.interval.HasFocus() and not getattr(self, '_interval_user_edited', False):
            self._write_interval(self.session.playback_controls().interval_text)
        if reschedule and self.session.playing and not self.session.waiting_for_page:
            self._schedule_playback_tick()

    def _show_power_tooltip(self, event):
        if not self._power_tip_visible:
            self._power_tip_visible = True
            self._tick_power_tooltip()
        event.Skip()

    def _tick_power_tooltip(self, _event=None):
        self._refresh_power_tooltip()
        if self._power_tip_visible and not self._is_closing:
            self._power_tooltip_timer.Start(POWER_TOOLTIP_REFRESH_MS, oneShot=True)

    def _leave_power_tooltip(self, event):
        target = self.power_mode
        focused = event.GetEventType() != wx.wxEVT_KILL_FOCUS and target.HasFocus()
        if not focused and not target.GetScreenRect().Contains(wx.GetMousePosition()):
            self._hide_power_tooltip()
        event.Skip()

    def _hide_power_tooltip(self):
        self._power_tip_visible = False
        self._power_tooltip_timer.Stop()
        if self._power_tooltip:
            self._power_tooltip.Hide()


    def _on_interval_text_edited(self, event):
        self._interval_user_edited = True
        event.Skip()


    def _write_interval(self, value):
        if self.interval.GetValue() != value:
            self.interval.ChangeValue(value)
        self._last_interval_writeback = value

    def _interval_for_submission(self):
        value = self.interval.GetValue()
        if not getattr(self, '_interval_user_edited', False) and value == getattr(self, '_last_interval_writeback', None):
            return self.session.playback_controls().manual_interval
        return value

    def _show_manual_interval(self, event):
        if not getattr(self, '_interval_user_edited', False):
            self._write_interval(self.session.playback_controls().manual_interval)
        event.Skip()

    def _commit_interval_control(self):
        edited = getattr(self, '_interval_user_edited', False)
        value = self.interval.GetValue()
        changed = False
        if edited or value != getattr(self, '_last_interval_writeback', None):
            try:
                changed = self.session.set_playback_interval(value, edited=edited)
            except ValueError as error:
                self._present_command_error(error)
                self._schedule_configuration_draft()
        self._interval_user_edited = False
        self._write_interval(self.session.playback_controls().interval_text)
        return changed

    def on_interval_changed(self, event):
        if self._commit_interval_control():
            self._schedule_playback_tick()
        event.Skip()

    def toggle_play(self, event):
        if self.session.replacing_input:
            return
        self._commit_interval_control()
        self.session.toggle_play_requested()
        if self.session.playing and self.session.waiting_for_page:
            self.show_img(preserve_text_value=True, submitted=True)
        else:
            self._sync_page_presentation()

    def on_playback_visibility_changed(self, event):
        event.Skip()
        if event.IsIconized():
            self.play_timer.Stop()
        elif self.session.playing:
            wx.CallAfter(self._schedule_playback_tick)

    def on_play_timer(self, event):
        if self.IsIconized():
            return
        if self.session.tick():
            self.show_img(submitted=True)
        else:
            self._sync_page_presentation()

    def _sync_page_presentation(self):
        if self.session.playing and not self.session.waiting_for_page:
            self._schedule_playback_tick()
        else:
            self.play_timer.Stop()
        label = "⏸" if self.session.playing else "▶"
        if self.play.GetLabel() != label:
            self.play.SetLabel(label)
        if not self.interval.HasFocus() and not getattr(self, '_interval_user_edited', False):
            self._write_interval(self.session.playback_controls().interval_text)
        self.update_status_bar_for_current_page()

    def _schedule_playback_tick(self):
        if getattr(self, '_is_closing', False) or self.IsIconized():
            return
        delay = self.session.playback_delay()
        if delay is not None:
            # A positive one-shot timer yields to wx paint and input events.
            # Round only to the 100 ns resolution of the native timer.
            milliseconds = min(2147483647, max(1, round(delay * 1000, 4)))
            if not getattr(self.play_timer, 'native', None):
                milliseconds = math.ceil(milliseconds)
            self.play_timer.Start(milliseconds, oneShot=True)

    def _schedule_frame_wait(self, retry_ms: int = 80):
        """Wait on the selected batch without advancing the native timer."""
        target_batch = self.session.requested_page()
        self._schedule_frame_wait_retry(target_batch, retry_ms, attempt=0)


    def _schedule_frame_wait_retry(self, target_batch: int, retry_ms: int = 80, attempt: int = 0):
        """短暂延迟后重新检查目标帧是否就绪，不改变 batch_idx，不跳帧"""
        self._cancel_pending_frame_wait()
        generation=self._frame_wait_generation

        def _check():
            if generation!=getattr(self,'_frame_wait_generation',None):
                return
            self._pending_frame_wait_timer = None
            if getattr(self, '_is_closing', False):
                return
            delay = self.session.video_wait_retry_delay(target_batch, retry_ms, attempt)
            if delay == 0:
                self.show_img()
            elif delay is not None:
                self._schedule_frame_wait_retry(target_batch, delay, attempt + 1)

        self._pending_frame_wait_timer = wx.CallLater(retry_ms, _check)


    def _cancel_pending_frame_wait(self):
        self._frame_wait_generation=getattr(self,'_frame_wait_generation',0)+1
        t = getattr(self, "_pending_frame_wait_timer", None)
        if t is not None:
            try:
                t.Stop()
            except Exception:
                pass
            self._pending_frame_wait_timer = None
