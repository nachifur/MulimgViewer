"""Status bar presentation for wxPython."""
import wx

from ...src.config_values import COMMAND_ERROR_DURATION_MS
from ...src.localization import tr
from ...src.status_bar import output_status_text, status_widths


class StatusBarMixin:
    def _init_status_bar(self):
        self._status_field_tooltips = [''] * 4
        style = self.main_status_bar.GetWindowStyleFlag() & ~(wx.STB_ELLIPSIZE_START | wx.STB_ELLIPSIZE_END)
        self.main_status_bar.SetWindowStyleFlag(style | wx.STB_ELLIPSIZE_MIDDLE)
        self.main_status_bar.Bind(wx.EVT_SIZE, self._on_status_bar_size)
        self.main_status_bar.Bind(wx.EVT_MOTION, self._on_status_bar_hover)
        self.main_status_bar.SetStatusText('Output: not set', 3)
        self._fit_status_fields()

    def _fit_status_fields(self):
        bar = self.main_status_bar
        width = bar.GetClientSize().width
        if width < 4:
            return
        scale = max(1, self.FromDIP(100)) / 100
        # Only the mode and position determine column widths. Paths and
        # export progress have a fixed share of the remaining space.
        measured = [bar.GetTextExtent(bar.GetStatusText(i)).width / scale for i in (0, 1)]
        widths = tuple(round(value*scale) for value in status_widths(width/scale, measured))
        widths = widths[:-1] + (width-sum(widths[:-1]),)
        if widths != getattr(self, '_status_widths', None):
            self._status_widths = widths
            bar.SetStatusWidths(list(widths))

    def _on_status_bar_size(self, event):
        self._fit_status_fields()
        event.Skip()

    def _on_status_bar_hover(self, event):
        bar = self.main_status_bar
        for field in range(4):
            if bar.GetFieldRect(field).Contains(event.GetPosition()):
                tip = self._status_field_tooltips[field] or bar.GetStatusText(field)
                if field == 0:
                    tip = self.session.image_status_tooltip(bar.GetStatusText(0), tr)
                current = bar.GetToolTip()
                if not current or current.GetTip() != tip:
                    bar.SetToolTip(tip)
                break
        event.Skip()

    def SetStatusText_(self, texts):
        changed = False
        for field, text in enumerate(texts[:self.Status_number]):
            if text != '-1':
                if field == 3:
                    state = self.session.export_state()
                    if state['active']:
                        text = state['message']
                text = output_status_text(str(text), tr) if field == 3 else tr(str(text))
                if field == 0 and self.accelerated_canvas:
                    text = f"{tr('Fast scroll')} | {text}"
                if self.main_status_bar.GetStatusText(field) != str(text):
                    self.main_status_bar.SetStatusText(str(text), field)
                    changed |= field < 2
                if hasattr(self, '_status_field_tooltips'):
                    self._status_field_tooltips[field] = str(text)
        if changed:
            self._fit_status_fields()

    def _update_save_tooltip(self, resumable):
        self.save_butoon.SetToolTip(self._shortcut_help['resumeSave' if resumable else 'save'])

    def _present_export_feedback(self):
        feedback = self.session.export_feedback(tr)
        text = feedback['text']
        bar = self.main_status_bar
        if bar.GetStatusText(3) != text:
            bar.SetStatusText(text, 3)
        self._status_field_tooltips[3] = text
        self.save_butoon.Enable(feedback['can_press'])
        self.menu_save.Enable(feedback['can_press'])
        self._update_save_tooltip(feedback['resumable'])

    def show_transient_command_error(self, text):
        self._transient_command_error = text
        timer = getattr(self, '_command_error_timer', None)
        if timer is not None:
            timer.Stop()
        self._command_error_timer = wx.CallLater(COMMAND_ERROR_DURATION_MS, self._clear_transient_command_error)
        self.update_status_bar_for_current_page()

    def _clear_transient_command_error(self):
        self._transient_command_error = None
        self._command_error_timer = None
        if self and not self._is_closing:
            self.update_status_bar_for_current_page()

    def update_status_bar_for_current_page(self):
        self._sync_navigation_availability()
        fields = self.session.status_fields(tr, box_enabled=self.select_img_box.Value,
                                           mode=self.choice_input_mode.GetSelection())
        transient = getattr(self, '_transient_command_error', None)
        if transient:
            fields[2] = transient, transient
        self.SetStatusText_([fields[0][0], fields[1][0], fields[2][0], '-1'])
        for i, (_, tip) in enumerate(fields[:3]):
            self._status_field_tooltips[i] = tip
