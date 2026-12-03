"""Settings sidebar, collapsible sections and width preferences."""
from ...src.config_values import (SIDEBAR_AUTO_WIDTH, SIDEBAR_KEYBOARD_STEP_DIP, SIDEBAR_RESIZE_KEYS,
                                 SIDEBAR_RESIZE_MODIFIERS, SIDEBAR_SHORTCUT_HINT, hotkey_parts, sidebar_width_dip)
import wx

from ...src.localization import tr
from ...src.image_encoding import CACHE_POLICY_FIELDS, SAVE_CONTROL_CONDITIONS

_SIDEBAR_WX_KEYS = {getattr(wx, f'WXK_{name}'): name for name in SIDEBAR_RESIZE_KEYS}


# Collapsible section widget
class SettingsSection(wx.Panel):
    """The FBP supplies one header button and one content panel.

    Keep the CollapsiblePane-style API so layout and existing callers can
    expand a section without knowing how its header is drawn.
    """
    def __init__(self,*args,**kwargs):
        super().__init__(*args,**kwargs)
        self._header=None
        self._content=None
        self._collapsed=False
        self._hover=False
        self._focused=False

    def Initialise(self):
        if self._header is not None:return
        self._header=next(c for c in self.GetChildren() if isinstance(c,wx.Button))
        self._content=next(c for c in self.GetChildren() if isinstance(c,wx.Panel))
        # The FBP body visibility is the default fold state.
        self._collapsed=not self._content.IsShown()
        self._title=self._header.GetLabel()
        self.SetName(self._title.replace('&&','&'))
        font=self._header.GetFont();font.MakeBold();self._header.SetFont(font)
        self._header.Bind(wx.EVT_ENTER_WINDOW,self._enter_header)
        self._header.Bind(wx.EVT_LEAVE_WINDOW,self._leave_header)
        self._header.Bind(wx.EVT_SET_FOCUS,self._focus_header)
        self._header.Bind(wx.EVT_KILL_FOCUS,self._blur_header)
        self.Bind(wx.EVT_SYS_COLOUR_CHANGED,self._theme_changed)
        self._update_caption()
        self._style()

    @staticmethod
    def _blend(base,ink,amount):
        return wx.Colour(*(round(a*(1-amount)+b*amount) for a,b in zip(base.Get()[:3],ink.Get()[:3])))

    def _style(self):
        base=wx.SystemSettings.GetColour(wx.SYS_COLOUR_3DFACE)
        ink=wx.SystemSettings.GetColour(wx.SYS_COLOUR_BTNTEXT)
        border=(wx.SystemSettings.GetColour(wx.SYS_COLOUR_HIGHLIGHT) if self._focused else self._blend(base,ink,.13))
        self.SetBackgroundColour(border)
        self._content.SetBackgroundColour(base)
        for child in self._content.GetChildren():
            if isinstance(child,(wx.StaticText,wx.CheckBox,wx.Slider)):child.SetBackgroundColour(base)
        self._header.SetBackgroundColour(self._blend(base,ink,.055 if self._hover or self._focused else .025))
        self._header.SetForegroundColour(ink)
        self.Refresh(False);self._header.Refresh(False)

    def _update_caption(self):
        arrow='\u25b8' if self._collapsed else '\u25be'
        self._header.SetLabel('  '+arrow+'  '+tr(self._title))
        action='Expand' if self._collapsed else 'Collapse'
        self._header.SetToolTip(tr(action)+' '+tr(self._title).replace('&&','&'))

    def GetPane(self):
        self.Initialise()
        return self._content

    def GetLabel(self):
        self.Initialise()
        return self._title

    def IsCollapsed(self):
        self.Initialise()
        return self._collapsed

    def Collapse(self,collapse=True):
        self.Initialise()
        collapse=bool(collapse)
        if collapse==self._collapsed:return
        self._collapsed=collapse
        self._content.Show(not collapse)
        self._update_caption()
        self.InvalidateBestSize();self.Layout()

    def Expand(self):self.Collapse(False)

    def _enter_header(self,event):
        self._hover=True;self._style();event.Skip()

    def _leave_header(self,event):
        self._hover=False;self._style();event.Skip()

    def _focus_header(self,event):
        self._focused=True;self._style();event.Skip()

    def _blur_header(self,event):
        self._focused=False;self._style();event.Skip()

    def _theme_changed(self,event):
        self._style();event.Skip()


# Sidebar controls and layout
class SettingsPanelMixin:
    def _settings_sections(self):
        return {name:control for name,control in vars(self).items()
                if isinstance(control,(SettingsSection,wx.CollapsiblePane))}

    def _capture_settings_sections(self):
        return {name:section.IsCollapsed() for name,section in self._settings_sections().items()}

    def _restore_settings_sections(self,states):
        states=states if isinstance(states,dict) else {}
        for name,section in self._settings_sections().items():
            value=states.get(name,self._gui_section_defaults[name])
            section.Collapse(value if isinstance(value,bool) else self._gui_section_defaults[name])
        self._layout_settings_sections()

    def _initialize_settings_panels(self):
        self._jpg_cache_group = self.cache_quality_follow_save.GetContainingSizer()
        self._png_cache_group = self.cache_png_compression_follow_save.GetContainingSizer()
        for widget in (self.save_format, self.pdf_compression, self.png_compression,
                       self.cache_save_format, self.cache_png_compression):
            widget.Bind(wx.EVT_CHOICE,self._on_save_encoding_change)
        for widget in (self.cache_quality_follow_save, self.cache_png_compression_follow_save,
                       self.parallel_to_sequential, self.parallel_sequential):
            widget.Bind(wx.EVT_CHECKBOX, self._on_save_encoding_change)
        for widget in (self.cache_frames, self.cache_multiplier, self.row_col, self.row_col_one_img):
            widget.Bind(wx.EVT_TEXT, self._on_save_encoding_change)
        directory = self.output_directory
        directory.SetWindowStyleFlag(directory.GetWindowStyleFlag() | wx.TE_PROCESS_ENTER)
        directory.Bind(wx.EVT_TEXT, self._on_output_directory_edit)
        directory.Bind(wx.EVT_KILL_FOCUS, self._commit_output_directory)
        directory.Bind(wx.EVT_TEXT_ENTER, self._commit_output_directory)
        for widget in (self.save_quality,self.cache_jpg_quality):
            widget.Bind(wx.EVT_SLIDER, self._on_save_encoding_change)
        self._sync_save_controls()

    def expand_settings_sections(self,event):
        for section in self._settings_sections().values():section.Expand()
        self._layout_settings_sections()
        self._schedule_configuration_draft()

    def collapse_settings_sections(self,event):
        for section in self._settings_sections().values():section.Collapse(True)
        self._layout_settings_sections()
        self._schedule_configuration_draft()

    def _on_save_encoding_change(self,event):
        self._sync_save_controls()
        if event is not None:event.Skip()

    def _sync_save_controls(self):
        values = dict(save_format=self.save_format.GetSelection(),
                      pdf_compression=self.pdf_compression.GetSelection(),
                      video_mode=self.video_mode.GetValue(), loaded_video=self.session.video_mode)
        for name, alternatives in SAVE_CONTROL_CONDITIONS.items():
            getattr(self, name).Enable(any(all(values[key] == value for key, value in condition.items())
                                          for condition in alternatives))
        self.save_quality_value.SetLabel(str(self.save_quality.GetValue()))
        from .configuration import control_value
        policy = self.session.cache_policy_feedback({
            name: control_value(name, getattr(self, name)) for name in CACHE_POLICY_FIELDS
        })
        jpg = policy['format'] == 0
        sizer = self.performance_settings_pane_content.GetSizer()
        if self.cache_quality_follow_save.IsShown() != jpg:
            sizer.Show(self._jpg_cache_group, jpg, recursive=True)
        if self.cache_png_compression_follow_save.IsShown() == jpg:
            sizer.Show(self._png_cache_group, not jpg, recursive=True)
        self.cache_jpg_quality.Show(policy['jpg_slider'])
        self.cache_jpg_quality.SetName(tr('Cache JPG quality'))
        self.cache_png_compression.Show(policy['png_choice'])
        self.cache_png_compression.SetName(tr('Cache PNG compression'))
        self.cache_quality_value.Show(policy['jpg_slider'])
        self.cache_quality_value.SetLabel(str(policy['jpg_quality']))
        width = self.cache_quality_value.GetTextExtent('100')[0] + self.FromDIP(4)
        if self.cache_quality_value.GetMinSize().width != width:
            self.cache_quality_value.SetMinSize((width, -1))

        png_label = tr(policy['png_label'])
        for checkbox, independent, caption, effective in (
            (self.cache_quality_follow_save, policy['jpg_independent'],
             'Use saved JPG quality', policy['jpg_quality']),
            (self.cache_png_compression_follow_save, policy['png_independent'],
             'Use saved PNG compression', png_label),
        ):
            label = (tr(caption) if independent or policy['auto'] else
                     tr('Using export value: {value}').format(value=effective))
            checkbox.SetLabel(label)

        summary = 'In use: {value}' if policy['applied'] else 'After refresh: {value}'
        format_label = tr(policy['format_label'])
        if not jpg or not policy['jpg_independent']:
            format_label += ' · ' + str(policy['jpg_quality'] if jpg else png_label)
        self.cache_format_result.SetLabel(tr(summary).format(value=format_label))
        self.cache_format_result.Show(policy['auto'])
        if policy['free_bytes'] is not None:
            self.cache_format_result.SetToolTip(tr('Estimated cache: {size} MiB. Free on drive: {free} MiB.').format(
                size=round(policy['estimated_bytes'] / 2**20), free=round(policy['free_bytes'] / 2**20)))
        else:
            self.cache_format_result.UnsetToolTip()
        if not getattr(self, '_cache_layout_pending', False):
            self._cache_layout_pending = True
            wx.CallAfter(self._layout_cache_controls)

    def _layout_cache_controls(self):
        self._cache_layout_pending = False
        self._layout_settings_sections()

    def _set_output_directory(self, value):
        self.out_path_str = str(value).strip()
        self.session.set_export_directory(self.out_path_str)
        if self.output_directory.GetValue() != self.out_path_str:
            self.output_directory.ChangeValue(self.out_path_str)
        self._present_export_feedback()

    def _on_output_directory_edit(self, event):
        # Keep the text as typed, including spaces within directory names.
        self.out_path_str = self.output_directory.GetValue().strip()
        event.Skip()

    def _commit_output_directory(self, event):
        if not self._is_closing:
            self._set_output_directory(self.output_directory.GetValue())
        if event is not None:
            event.Skip()

    def on_settings_section_changed(self,event):
        if event is not None:
            section=event.GetEventObject().GetParent()
            if isinstance(section,SettingsSection):section.Collapse(not section.IsCollapsed())
            event.Skip()
        # A section only changes the settings layout, never the viewer size.
        wx.CallAfter(self._layout_settings_sections)
        self._schedule_configuration_draft()

    def _layout_settings_sections(self):
        if getattr(self,'_is_closing',False) or self.IsBeingDeleted():return
        # First establish the available width, then measure wrapped rows.
        # A second pass accounts for the settings scrollbar taking width.
        for _ in range(2):
            self.scrolledWindow_set.Layout()
            for child in self.scrolledWindow_set.GetChildren():
                if isinstance(child,(SettingsSection,wx.CollapsiblePane)):
                    child.GetPane().Layout();child.GetPane().InvalidateBestSize()
                    child.InvalidateBestSize()
            self.scrolledWindow_set.InvalidateBestSize()
            self.scrolledWindow_set.Layout()
            self.scrolledWindow_set.FitInside()
        self._refresh_power_tooltip()
        if (self._sidebar_ready and not self._sidebar_applying and not self.hidden_flag
                and self._sidebar_preferred_dip is None and self.width_setting != self._automatic_sidebar_width()):
            self._schedule_sidebar_layout()

    # Sidebar width and sash events
    def _initialize_sidebar_layout(self):
        self._sidebar_ready=False
        self._sidebar_applying=False
        self._sidebar_layout_pending=False
        self._sidebar_preferred_dip=None
        self.width_setting=self.FromDIP(260)
        self.width_setting_=self.width_setting
        self.split_changing=False
        self.SashPosition=0
        self.init_min_size()
        self.viewer_settings_splitter.SetMinimumPaneSize(self.FromDIP(80))
        self.viewer_settings_splitter.SetSashGravity(1.0)
        self.viewer_settings_splitter.SetToolTip('Drag to resize settings; double-click to restore automatic width.')
        self.viewer_settings_splitter.Bind(wx.EVT_SIZE,self._sidebar_size_changed)
        self.viewer_settings_splitter.Bind(wx.EVT_SPLITTER_DCLICK,self._sidebar_reset_width)
        self.viewer_settings_splitter.Bind(wx.EVT_MOUSE_CAPTURE_LOST,self._sidebar_capture_lost)
        if hasattr(wx,'EVT_DPI_CHANGED'):self.Bind(wx.EVT_DPI_CHANGED,self._sidebar_size_changed)
        # A scrolled settings form must not determine the initial frame height.
        # Retain explicit FBP frame sizes; replace unusably narrow fitted sizes.
        self.SetMinSize(self.FromDIP(wx.Size(480,320)))
        if self.Size.width<self.FromDIP(600):
            size=self.FromDIP(wx.Size(1000,700))
            if wx.Display.GetCount():
                index=wx.Display.GetFromWindow(self)
                area=wx.Display(0 if index==wx.NOT_FOUND else index).GetClientArea()
                size=wx.Size(min(size.width,area.width),min(size.height,area.height))
            self.SetSize(size)
        self.Layout()
        self._sidebar_ready=True
        self._apply_sidebar_width()

    def _sidebar_bounds(self):
        available=max(1,self.viewer_settings_splitter.ClientSize.width-self.viewer_settings_splitter.GetSashSize())
        minimum=min(self.FromDIP(160),max(1,available//2))
        maximum=max(minimum,available-min(self.FromDIP(120),max(1,available//2)))
        return available,minimum,maximum

    def _automatic_sidebar_width(self):
        content=self.scrolledWindow_set.GetSizer().GetMinSize().width
        scrollbar=wx.SystemSettings.GetMetric(wx.SYS_VSCROLL_X,self.scrolledWindow_set)
        policy = SIDEBAR_AUTO_WIDTH
        preferred = max(self.FromDIP(policy['minimum']), content + max(0, scrollbar) + self.FromDIP(policy['padding']))
        available, minimum, maximum = self._sidebar_bounds()
        return min(maximum, max(minimum, min(preferred, self.FromDIP(policy['maximum']),
                                            int(available * policy['window_share']))))

    def _apply_sidebar_width(self):
        if (not getattr(self,'_sidebar_ready',False) or self._sidebar_applying
                or self.split_changing or getattr(self,'_is_closing',False)):return
        splitter=self.viewer_settings_splitter
        if splitter.ClientSize.width<=self.FromDIP(160):return
        self._sidebar_applying=True
        try:
            if self.hidden_flag:
                if splitter.IsSplit():splitter.Unsplit(self.scrolledWindow_set)
                self.width_setting=0
                self.SashPosition=splitter.ClientSize.width
                return
            available,minimum,maximum=self._sidebar_bounds()
            preferred=(self._automatic_sidebar_width() if self._sidebar_preferred_dip is None
                       else self.FromDIP(self._sidebar_preferred_dip))
            width=min(maximum,max(minimum,preferred))
            position=available-width
            if not splitter.IsSplit():
                self.scrolledWindow_set.Show()
                splitter.SplitVertically(self.scrolledWindow_img,self.scrolledWindow_set,position)
            elif splitter.GetSashPosition()!=position:splitter.SetSashPosition(position)
            splitter.UpdateSize()
            self.SashPosition=splitter.GetSashPosition()
            self.width_setting=self.scrolledWindow_set.Size.width
            self.width_setting_=self.width_setting
            if hasattr(self,'_layout_settings_sections'):self._layout_settings_sections()
        finally:self._sidebar_applying=False

    def _sidebar_size_changed(self,event):
        event.Skip()
        self._schedule_sidebar_layout()

    def _schedule_sidebar_layout(self):
        if not self._sidebar_ready or self._sidebar_layout_pending:
            return
        self._sidebar_layout_pending = True
        wx.CallAfter(self._sidebar_finish_resize)

    def _sidebar_finish_resize(self):
        self._sidebar_layout_pending=False
        if getattr(self,'_is_closing',False):return
        self._apply_sidebar_width()

    def _sidebar_sash_changing(self,event):
        if self._sidebar_applying or self.hidden_flag:
            event.Skip();return
        # Do not lay out parents or change minimum sizes while the mouse owns
        # the native sash. The proposed position is already in splitter pixels.
        self.split_changing=True
        available,minimum,maximum=self._sidebar_bounds()
        event.SetSashPosition(min(available-minimum,max(available-maximum,event.GetSashPosition())))
        event.Skip()

    def _sidebar_sash_changed(self,event):
        if self._sidebar_applying or not self.split_changing:
            event.Skip();return
        available,minimum,maximum=self._sidebar_bounds()
        width=min(maximum,max(minimum,available-event.GetSashPosition()))
        self._set_sidebar_preference(self.ToDIP(width))
        self.auto_layout(frame_resize=True)
        event.Skip()

    def _sidebar_capture_lost(self,event):
        self.split_changing=False
        self._sidebar_size_changed(event)

    def _sidebar_reset_width(self,event):
        event.Veto()  # Double-click restores width rather than unsplitting.
        self._set_sidebar_preference(None)

    def _update_sidebar_tooltip(self):
        hint = tr('Drag to resize settings; double-click to restore automatic width.')
        self.viewer_settings_splitter.SetToolTip(f'{hint}\n{SIDEBAR_SHORTCUT_HINT}')

    def _handle_sidebar_shortcut(self, event):
        key = _SIDEBAR_WX_KEYS.get(event.GetKeyCode())
        if key is None or self.hidden_flag or event.GetModifiers() != (wx.MOD_ALT | wx.MOD_SHIFT):
            return False
        if (SIDEBAR_RESIZE_MODIFIERS, key) in map(hotkey_parts, self.hotkeys.values()):
            return False
        if key == 'HOME':
            self._set_sidebar_preference(None)
        else:
            _, minimum, maximum = self._sidebar_bounds()
            step = self.FromDIP(SIDEBAR_KEYBOARD_STEP_DIP)
            width = self.width_setting + (step if key == 'LEFT' else -step)
            self._set_sidebar_preference(self.ToDIP(min(maximum, max(minimum, width))))
        return True

    def _set_sidebar_preference(self, width):
        self.split_changing = False
        self._sidebar_preferred_dip = width
        self._apply_sidebar_width()
        self._schedule_configuration_draft()

    def _restore_sidebar_width(self, window_state):
        self._sidebar_preferred_dip=sidebar_width_dip(window_state)
        self.Layout()
        self._apply_sidebar_width()
