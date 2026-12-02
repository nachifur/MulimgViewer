"""Application GUI composition, image browsing and shared viewer event coordination."""
import threading
from concurrent.futures import CancelledError
from pathlib import Path
import weakref
import wx
from .main_gui import MulimgViewerGui
from .. import __version__ as VERSION
from . import localization
from ..src.localization import CANVAS_MENU_LABELS, tr
from ..src.config_values import FIT_WINDOW_MINIMUM, STAGED_VIEW_CONTROLS
from .about import About
from .context_menu import popup_canvas_menu
from .index_table import IndexTable
from ..src.viewer_backend import ViewerBackend
from ..src.utils import get_resource_path, latest_release_tag
from .tiled_canvas import TiledImageCanvas
from ..src.canvas import tiled_display
from ..src.cache_layout import clear_cache_on_startup


from .desktop_video import VideoSourceDialogs
from .playback_controls import NavigationMixin, PerformanceTooltip, VideoPlaybackMixin
from .status_bar import StatusBarMixin
from .configuration import ConfigurationMixin, WX_KEY_EDITORS, confirm_viewer_action, control_value
from .settings_panel import SettingsPanelMixin, SettingsSection


def _canvas_bitmap(image, prepared_rgba):
    pixels = prepared_rgba if prepared_rgba is not None else image.tobytes()
    return wx.Bitmap.FromBufferRGBA(*image.size, pixels)


class MulimgViewer(SettingsPanelMixin, NavigationMixin, StatusBarMixin, VideoPlaybackMixin, ConfigurationMixin, MulimgViewerGui):
    """Compose generated widgets with playback/configuration event handlers.

    Mixins precede the generated GUI so event bindings resolve the concrete
    handlers. ViewerSession owns navigation, rendering and background work.
    """

    def __init__(self, parent, default_path=None, *, session_profile=None, cache_root=None):
        if cache_root is not None:
            clear_cache_on_startup(cache_root)
        super().__init__(parent)
        # wxFormBuilder emits explicit toolbar dimensions in 96-DPI pixels.
        self._toolbar_dip_sizes = [
            (control, control.GetMinSize()) for control in self.playback_toolbar_panel.GetChildren()
            if control.GetMinSize() != wx.DefaultSize]
        self._scaled_layout_items = []
        self._scaled_grid_gaps = []
        for panel in (self.playback_toolbar_panel, self.scrolledWindow_set):
            self._remember_layout_spacing(panel)
        self._follow_system_scale = False
        self._toolbar_width = None
        self._toolbar_layout_pending = False
        self.playback_toolbar_panel.Bind(wx.EVT_SIZE, self._toolbar_resized)
        self._size_toolbar_controls()
        if hasattr(wx, 'EVT_DPI_CHANGED'):
            self.Bind(wx.EVT_DPI_CHANGED, self._toolbar_dpi_changed)
        owner_ref = weakref.ref(self)
        def metrics_ready():
            def update():
                owner = owner_ref()
                if owner is not None and not getattr(owner, '_is_closing', True):
                    owner._refresh_power_tooltip()
            wx.CallAfter(update)
        self.session = ViewerBackend.open_session(
            cache_root=cache_root, frame_output="pixels",
            dispatch=wx.CallAfter, metrics_ready=metrics_ready)
        self.session.bind_pixel_presenter(self._paint_current_page, self._on_page_presentation_changed,
                                          self.playback_interval_changed)
        step = self.session.canvas_viewport_step()
        self.scrolledWindow_img.SetScrollRate(step, step)
        self.video_dialogs = VideoSourceDialogs(self)
        self._initialize_configuration_paths(session_profile)
        pos = self.GetPosition()
        size = self.GetSize()
        self._normal_window_pos = (pos[0], pos[1])
        self._normal_window_size = (size[0], size[1])
        self._is_closing = False
        self._power_tip_visible = False
        self._power_tooltip = None
        self._power_tip_text = ''

        self._initialize_hotkeys()
        self.Bind(wx.EVT_CHAR_HOOK, self._handle_viewer_key)
        self.Bind(wx.EVT_CLOSE, self.close)

        # parameter
        self.out_path_str = ""
        self.Status_number = self.main_status_bar.GetFieldsCount()
        self.img_size = [-1, -1]
        self.width, self.height = FIT_WINDOW_MINIMUM
        self.start_flag = 0
        self._drag_capture = None
        self.x_0 = -1
        self.y_0 = -1
        self.accelerated_canvas = False
        self.indextablegui = None
        self.aboutgui = None
        self._manual_source_selector = None
        self._available_update = None
        self.icon = wx.Icon(get_resource_path(
            'mulimgviewer.png'), wx.BITMAP_TYPE_PNG)
        self.SetIcon(self.icon)
        self._init_status_bar()
        self.set_title_font()
        self.hidden_flag = 0
        self.magnifier.SetToolTip("Magnifier")
        self.rotation.SetToolTip("Rotate")
        self.flip.SetToolTip("Flip")
        self._initialize_sidebar_layout()
        self.play_timer = wx.Timer(self)
        self.Bind(wx.EVT_TIMER, self.on_play_timer, self.play_timer)
        self.Bind(wx.EVT_ICONIZE, self.on_playback_visibility_changed)

        # Draw color to box
        self.colourPicker_draw.Bind(
            wx.EVT_COLOURPICKER_CHANGED, self.draw_color_change)

        self.version = VERSION
        self.check_version()

        self.refresh_algorithm_list()
        self._initialize_settings_panels()
        localization.install_language_menu(self)
        self._capture_configuration_defaults()

        self.load_configuration(None, config_name="session_config.json")
        self._apply_display_scale()
        self.Bind(wx.EVT_CONTEXT_MENU, self.on_right_click)
        self._bind_control_events()
        if not self.session.has_source:self.update_status_bar_for_current_page()
        self._bind_settings_wheel_guard()

        def _bind_accel_guard_recursive(parent, in_editor=False):
            for child in parent.GetChildren():
                tracks_focus = in_editor or isinstance(child, WX_KEY_EDITORS)
                if tracks_focus:
                    child.Bind(wx.EVT_SET_FOCUS, self.disable_accel)
                    child.Bind(wx.EVT_KILL_FOCUS, self.enable_accel)
                _bind_accel_guard_recursive(child, tracks_focus)
        _bind_accel_guard_recursive(self)
        self._sync_accelerator_focus()
        self._restore_window_state()
        self._apply_sidebar_width()
        self._bind_configuration_edits()
        if default_path:
            self._open_input([default_path], 0, video=False, asynchronous=True)

    def _refresh_language(self):
        self._language_items[localization.current_language()].Check(True)
        for section in self._settings_sections().values():
            if isinstance(section, SettingsSection):
                section._update_caption()
        self.update_hotkey_menu_labels()
        self._update_shortcut_help()
        self._update_sidebar_tooltip()
        self._sync_title_controls()
        self._sync_save_controls()
        self.update_status_bar_for_current_page()
        self._present_export_feedback()
        self._refresh_power_tooltip()
        for key in ('cache_frames', 'cache_multiplier'):
            field = getattr(self, key)
            effective = getattr(field, '_invalid_cache_effective', None)
            if effective is not None:
                field.SetToolTip(self.session.cache_validation_message(key, effective, tr))
        self._layout_settings_sections()

    def _bind_control_events(self):
        self.choice_input_mode.Bind(wx.EVT_CHOICE, self.on_input_mode_changed)
        self.power_mode.Bind(wx.EVT_ENTER_WINDOW, self._show_power_tooltip)
        self.power_mode.Bind(wx.EVT_SET_FOCUS, self._show_power_tooltip)
        self.power_mode.Bind(wx.EVT_LEAVE_WINDOW, self._leave_power_tooltip)
        self.power_mode.Bind(wx.EVT_KILL_FOCUS, self._leave_power_tooltip)
        self.power_mode.Bind(wx.EVT_CHOICE, self.on_power_mode_changed)
        self.interval.Bind(wx.EVT_TEXT, self._on_interval_text_edited)
        self.interval.Bind(wx.EVT_SET_FOCUS, self._show_manual_interval)
        self.show_all_func.Bind(wx.EVT_CHECKBOX, self.on_show_all_func_changed)
        self.show_custom_func.Bind(wx.EVT_CHECKBOX, self.on_show_custom_func_changed)
        self.addfunc.Bind(wx.EVT_CHAR_HOOK, self._handle_custom_algorithm_key)
        self.delfunc.Bind(wx.EVT_BUTTON, self.remove_custom_algorithm)
        self._page_text_edited = False
        self._page_edit_version = 0
        self.slider_value.Bind(wx.EVT_TEXT, self._note_page_edit)

        for field, commit, on_enter in (
            (self.interval, self.on_interval_changed, self.on_interval_changed),
            (self.cache_frames, self.on_cache_num_change, self.on_video_field_enter),
            (self.cache_multiplier, self.on_cache_num_change, self.on_video_field_enter),
        ):
            field.SetWindowStyleFlag(field.GetWindowStyleFlag() | wx.TE_PROCESS_ENTER)
            field.Bind(wx.EVT_KILL_FOCUS, commit)
            field.Bind(wx.EVT_TEXT_ENTER, on_enter)

    def _handle_custom_algorithm_key(self, event):
        if event.GetKeyCode() in (wx.WXK_RETURN, wx.WXK_NUMPAD_ENTER):
            self.add_custom_algorithm(event)
            return
        event.Skip()

    def _settings_values(self):
        values = {name: control_value(name, widget) for name, widget in self._config_controls.items()}
        values['interval'] = self._interval_for_submission()
        values['output_directory'] = self.out_path_str
        return values

    def _present_playback_settings(self, result, *, submitted=None, show_applied_skip=True):
        feedback = self.session.playback_feedback(result, tr)
        values = feedback['values']
        if submitted is not None:
            current = self._settings_values()
            values = {key: value for key, value in values.items() if current[key] == submitted[key]}
            feedback['values'] = values
        if result.interval_changed:
            self._schedule_playback_tick()
        if result.budget_changed:
            self._refresh_power_tooltip()
        self._present_cache_settings(feedback)
        if 'interval' in values:
            self._interval_user_edited = False
            self._write_interval(feedback['interval_text'])
        if show_applied_skip and 'skip_frames' in values and self.row_col13.GetValue() != values['skip_frames']:
            self.row_col13.ChangeValue(values['skip_frames'])

    def _present_cache_settings(self, feedback):
        values = feedback['values']
        for key in ('cache_frames', 'cache_multiplier'):
            if key not in values:
                continue
            effective = values[key]
            field = getattr(self, key)
            if not hasattr(field, '_cache_input_background'):
                field._cache_input_background = field.GetBackgroundColour()
                tip = field.GetToolTip()
                if not hasattr(field, '_cache_input_tip'):
                    field._cache_input_tip = tip.GetTip() if tip else 'Integer >= 1'
            field._invalid_cache_effective = effective if key in feedback['errors'] else None
            if field._invalid_cache_effective is not None:
                field.SetBackgroundColour(wx.Colour(255, 225, 225))
                field.SetToolTip(feedback['errors'][key])
            else:
                field.SetBackgroundColour(field._cache_input_background)
                field.SetToolTip(tr(field._cache_input_tip))
                if field.GetValue() != str(effective):
                    field.ChangeValue(str(effective))
            field.Refresh()
        self.update_status_bar_for_current_page()

    def _blur_settings_field(self):
        """刷新/回车提交后, 如果光标还停在设置区的输入框里, 把焦点挪走。

        否则输入框一直闪着 "|" 光标, 看着就像刚才那次修改没提交上去。
        """
        try:
            focus = wx.Window.FindFocus()
        except Exception:
            return
        if focus is None:
            return
        settings = getattr(self, "scrolledWindow_set", None)
        node = focus
        while node is not None:
            if node is settings:
                break
            node = node.GetParent()
        else:
            return
        target = getattr(self, "refresh_button", None)
        if target is None:
            return
        try:
            target.SetFocus()
        except Exception:
            pass

    def on_video_field_enter(self, event):
        """在视频设置的数值框里按回车: 立刻提交, 并把光标收掉。"""
        self.on_cache_num_change(None)
        self._moving_cache_focus = True
        try:
            self._blur_settings_field()
        finally:
            self._moving_cache_focus = False

    def on_cache_num_change(self, event):
        if not self._is_closing and not getattr(self, '_moving_cache_focus', False):
            result = self.session.change_cache_settings(
                {key: getattr(self, key).GetValue() for key in ('cache_frames', 'cache_multiplier')})
            if result is not None:
                if self.session.has_source and self.session.waiting_for_page:
                    self.show_img(submitted=True)
                self._present_cache_settings(self.session.playback_feedback(result, tr))
        if event is not None:
            event.Skip()

    def on_power_mode_changed(self, event):
        try:
            changed = self.session.change_power_mode(self.power_mode.GetSelection() + 1)
        except ValueError as error:
            self.power_mode.SetSelection(self.session.applied_power_mode - 1)
            self._schedule_configuration_draft()
            self._present_command_error(error)
        else:
            if changed:
                self._refresh_power_tooltip()
                if self.session.has_source:
                    self.show_img(submitted=True)
        if event is not None:
            event.Skip()

    def _refresh_power_tooltip(self):
        if getattr(self, '_is_closing', False):
            return
        self._power_tip_text = self.session.performance_tooltip(tr)
        if self._power_tip_visible and self.power_mode.IsShownOnScreen():
            if self._power_tooltip is None:
                self._power_tooltip = PerformanceTooltip(self.power_mode)
            self._power_tooltip.present(self._power_tip_text)


    def parallel_sequential_fc(self, event):
        self._stage_view_control('parallel_sequential')

    def parallel_to_sequential_fc(self, event):
        self._stage_view_control('parallel_to_sequential')

    def _stage_view_control(self, name):
        rule = STAGED_VIEW_CONTROLS[name]
        other = rule['uncheck']
        if other and getattr(self, name).Value:
            getattr(self, other).SetValue(False)
        self._schedule_configuration_draft()

    def check_version(self):
        version = self.version
        viewer = weakref.ref(self)

        def notify(tag):
            owner = viewer()
            if owner is None or owner._is_closing:
                return
            active = wx.GetActiveWindow()
            dialog_open = isinstance(active, wx.Dialog) and active.IsModal()
            if not owner.aboutgui and (owner._manual_source_selector or owner.indextablegui
                                       or owner.IsIconized() or dialog_open):
                wx.CallLater(200, notify, tag)
                return
            owner.about_gui(None, update=True, new_version=tag)

        def check():
            tag = latest_release_tag(version)
            if tag:
                wx.CallAfter(notify, tag)

        threading.Thread(target=check, daemon=True, name='check-release').start()

    def set_title_font(self):
        self.title_font.SetItems([name for name, _ in self.session.font_catalog])
        if self.session.font_catalog:
            self.title_font.SetSelection(0)

    def frame_resize(self, event):
        if getattr(self, '_power_tip_visible', False):
            self._hide_power_tooltip()
        if not self.IsMaximized() and not self.IsIconized():
            pos = self.GetPosition()
            size = self.GetSize()
            self._normal_window_pos = (pos[0], pos[1])
            self._normal_window_size = (size[0], size[1])
        self.auto_layout(frame_resize=True)

    def _open_input(self, paths, mode, *, video, asynchronous=False, completed=None, parallel_list=None):
        paths = [str(path) for path in paths]
        options = self.session.capture_input_settings(
            self._settings_values(), mode, video,
            interval_edited=getattr(self, '_interval_user_edited', False))
        try:
            if asynchronous:
                pending = self.session.submit_load(paths, options, parallel_list=parallel_list)
                self.update_status_bar_for_current_page()
                def ready(future):
                    if self.session.is_closed:
                        return
                    if wx.IsMainThread():
                        self._complete_input_load(future, mode, completed)
                    else:
                        wx.CallAfter(self._complete_input_load, future, mode, completed)
                pending.add_done_callback(ready)
                return True
            self.session.load(paths, options, parallel_list=parallel_list)
        except (OSError, ValueError, RuntimeError, IndexError, TypeError) as error:
            self.update_status_bar_for_current_page()
            if completed is not None:
                completed(False, str(error))
            return False
        self._present_input(mode)
        return True

    def _complete_input_load(self, pending, mode, completed):
        if self.session.is_closed:
            return
        try:
            pending.result()
        except (OSError, ValueError, RuntimeError, IndexError, TypeError) as error:
            self.update_status_bar_for_current_page()
            if completed is not None:
                completed(False, str(error))
        else:
            self._present_input(mode)
            if completed is not None:
                completed(True)

    def on_input_mode_changed(self, event):
        self.session.select_input_mode(self.choice_input_mode.GetSelection())
        self.update_status_bar_for_current_page()
        event.Skip()

    def _cancel_source_input(self, mode, *, video=None, input_revision=None):
        video = self.session.input_video_mode if video is None else video
        self.session.cancel_source_selection(mode, video, input_revision=input_revision)
        self.update_status_bar_for_current_page()

    def _present_input(self, mode):
        self._page_text_edited = False
        self.choice_input_mode.SetSelection(mode)
        self.video_mode.SetValue(self.session.video_mode)
        self._sync_save_controls()
        self.play_timer.Stop()
        self._cancel_pending_frame_wait()
        self.play.SetLabel("▶")
        self._interval_user_edited = False
        self._present_layout(True)
        self.show_img(submitted=True)
        self._reset_image_view_origin()

    def open_all_img(self, event):
        try:
            return self._open_all_img(event)
        except Exception as error:
            self.session.report_input_failure(
                tr('Unable to open input: {error}').format(error=tr(str(error))),
                mode=self.choice_input_mode.GetSelection())
            self.update_status_bar_for_current_page()
            return False

    def _open_all_img(self, event):
        input_mode = self.choice_input_mode.GetSelection()
        if input_mode == 0:
            return self.one_dir_mul_img(event)
        if input_mode == 1:
            return self.one_dir_mul_dir_auto(event)
        if input_mode == 2:
            return self.one_dir_mul_dir_manual(event)
        if input_mode == 3:
            return self.onefilelist(event)

    def one_dir_mul_dir_auto(self, event):
        if self.session.input_video_mode:
            return self.video_dialogs.select_video(1, asynchronous=event is not None)

        locations = self.session.picker_locations
        dlg = wx.DirDialog(self, tr("Parallel auto choose input dir"), locations.initial('open', 1, False),
                       wx.DD_DEFAULT_STYLE | wx.DD_DIR_MUST_EXIST)
        try:
            if dlg.ShowModal() != wx.ID_OK:
                self._cancel_source_input(1)
                return False
            path = dlg.GetPath()
            locations.remember('open', path, 1, False)
            return self._open_input([path], 1, video=False, asynchronous=event is not None)
        finally:
            dlg.Destroy()

    def close(self, event):
        if self._is_closing:
            return
        self._cancel_canvas_drag()
        self._is_closing = True
        try:
            self._save_session_configuration()
        except (OSError, ValueError) as exc:
            print(f"[Config] Unable to save last session: {exc}")
        self._save_window_state()

        # ★ 修复：先停止所有后台任务，避免 rmtree 失败或线程残留
        try:
            self.play_timer.Stop()
        except Exception:
            pass
        # 取消未开始的 pending frame wait，避免回调访问已销毁的窗口
        try:
            if hasattr(self, "_cancel_pending_frame_wait"):
                self._cancel_pending_frame_wait()
        except Exception:
            pass

        self.session.close(wait=False, remove_cache=True)

        if hasattr(self, 'show_bmp_in_panel'):
            del self.show_bmp_in_panel

        import gc
        gc.collect()

        if hasattr(self, "indextablegui") and self.indextablegui:
            self.indextablegui.Destroy()
        if hasattr(self, "aboutgui") and self.aboutgui:
            self.aboutgui.Destroy()

        # ★ 修复：Destroy 自身
        try:
            self.Destroy()
        except Exception:
            pass

        # ★ 修复：通知主循环退出，确保程序完全终止
        try:
            wx.Exit()
        except Exception:
            pass


    def one_dir_mul_dir_manual(self, event):
        from .path_select import PathSelectFrame

        selector = self._manual_source_selector
        if selector and not selector.IsBeingDeleted():
            selector.Raise()
            if selector.IsEnabled():
                selector.paths_text.SetFocus()
            return True

        video = self.session.input_video_mode
        input_revision = self.session.input_revision

        def open_sources(paths, completed):
            self._open_input(paths, 2, video=video, asynchronous=True, completed=completed)

        def release_selector():
            self._manual_source_selector = None

        selector = self._manual_source_selector = PathSelectFrame(
            self, video=video, paths=self.session.manual_source_paths(),
            picker_locations=self.session.picker_locations,
            open_sources=open_sources, on_dismiss=release_selector,
            on_cancel=lambda: self._cancel_source_input(2, video=video, input_revision=input_revision))
        selector.Show()
        selector.Raise()
        selector.paths_text.SetFocus()
        return True

    #b5
    def last_img(self, event):
        self._step_page(-1)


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
        self.session.pause_tasks()
        if playing:
            self._sync_page_presentation()

    def cancel_save_task(self,event):
        from .save_controls import cancel_current_save
        cancel_current_save(self,event)

    def save_img(self, event):
        from .save_controls import start_save
        start_save(self,event)

    def _remember_layout_spacing(self, window):
        # wx already scales native fonts and best sizes. FormBuilder sizer
        # borders and grid gaps, however, are specified in layout units.
        def visit(sizer):
            if isinstance(sizer, wx.GridSizer):
                self._scaled_grid_gaps.append((sizer, sizer.GetHGap(), sizer.GetVGap()))
            for item in sizer.GetChildren():
                if item.GetBorder():
                    self._scaled_layout_items.append((item, item.GetBorder()))
                if item.IsSizer():
                    visit(item.GetSizer())

        if window.GetSizer():
            visit(window.GetSizer())
        for child in window.GetChildren():
            self._remember_layout_spacing(child)

    def _apply_display_scale(self, *, monitor_changed=False, enabled=None):
        if enabled is None:
            enabled = self._follow_system_scale if monitor_changed else self.follow_system_scale.GetValue()
        factor = (self.GetDPIScaleFactor() / self.GetContentScaleFactor()) if enabled else 1.0
        self._follow_system_scale = enabled
        if getattr(self, '_layout_spacing_factor', 1.0) == factor:
            return
        self._layout_spacing_factor = factor
        for item, border in self._scaled_layout_items:
            item.SetBorder(round(border * factor))
        for grid, horizontal, vertical in self._scaled_grid_gaps:
            grid.SetHGap(round(horizontal * factor))
            grid.SetVGap(round(vertical * factor))
        self.playback_toolbar_panel.Layout()
        self.scrolledWindow_set.Layout()
        self.scrolledWindow_set.FitInside()
        self.Layout()

    def _toolbar_resized(self, event):
        event.Skip()
        width = self.playback_toolbar_panel.GetClientSize().width
        if width != self._toolbar_width and not self._toolbar_layout_pending:
            self._toolbar_layout_pending = True
            wx.CallAfter(self._fit_toolbar_rows)

    def _fit_toolbar_rows(self):
        self._toolbar_layout_pending = False
        if not self or not self.playback_toolbar_panel.IsShown():
            return
        panel = self.playback_toolbar_panel
        width = panel.GetClientSize().width
        if width < 1:
            return
        self._toolbar_width = width
        wrap = panel.GetSizer()
        wrap.InformFirstDirection(wx.HORIZONTAL, width, -1)
        height = wrap.CalcMin().height
        if panel.GetMinHeight() != height:
            panel.SetMinSize((-1, height))
            self.Layout()
        panel.Layout()

    def _size_toolbar_controls(self):
        panel = self.playback_toolbar_panel
        for control, dip_size in self._toolbar_dip_sizes:
            control.SetMinSize(panel.FromDIP(dip_size))
        panel.InvalidateBestSize()
        panel.Layout()
        self.Layout()

    def _toolbar_dpi_changed(self, event):
        event.Skip()
        wx.CallAfter(self._refresh_monitor_scale)

    def _refresh_monitor_scale(self):
        self._size_toolbar_controls()
        self._apply_display_scale(monitor_changed=True)
        self._fit_toolbar_rows()
        image = getattr(self, 'show_bmp_in_panel', None)
        if image is not None:
            self.display_bitmap(self.session.video_mode, image)

    def _set_page_total_label(self, total):
        label = str(total)
        if self.slider_value_max.GetLabel() != label:
            self.slider_value_max.SetLabel(label)
            self._fit_toolbar_rows()

    def refresh(self, event, *, check_sources=True, zoom_direction=None):
        self._sync_title_controls()
        options = self._settings_values()
        page_version = self._page_edit_version
        focus = wx.Window.FindFocus() if zoom_direction is None else None
        page = self.slider_value.GetValue() if self._page_text_edited or event is None else None
        args = dict(page=page, magnifier=self.magnifier.Value,
                    interval_edited=getattr(self, '_interval_user_edited', False), check_sources=check_sources)
        if event is None and zoom_direction is None:
            try:
                result = self.session.refresh_settings(options, **args)
            except (OSError, ValueError, TypeError, RuntimeError) as error:
                self._present_command_error(error)
            else:
                self._present_refresh(result, options, page_version, focus)
            return
        try:
            pending = self.session.submit_refresh(options, **args, zoom_direction=zoom_direction,
                                                  accelerated=self.accelerated_canvas)
        except (OSError, ValueError, TypeError, RuntimeError) as error:
            self._present_command_error(error)
            return
        if not pending.done():
            self.update_status_bar_for_current_page()

        def completed(future):
            if self.session.is_closed:
                return
            if wx.IsMainThread():
                self._finish_refresh(future, options, page_version, focus)
            else:
                wx.CallAfter(self._finish_refresh, future, options, page_version, focus)

        pending.add_done_callback(completed)

    def _finish_refresh(self, pending, submitted, page_version, focus):
        if self.session.is_closed:
            return
        try:
            outcome = pending.result()
        except CancelledError:
            return
        except (OSError, ValueError, TypeError, RuntimeError) as error:
            self._present_command_error(error)
        else:
            if outcome.scale is not None and self.show_scale.GetValue() == outcome.scale_input:
                self.show_scale.ChangeValue(outcome.scale)
            self._present_refresh(outcome.result, submitted, page_version, focus)

    def _present_command_error(self, error):
        if self.session.has_status_error(error):
            self.update_status_bar_for_current_page()
        else:
            self.show_transient_command_error(tr(str(error)))

    def _present_refresh(self, result, submitted, page_version, focus):
        move_focus = (self.session.video_mode and focus is not None and wx.Window.FindFocus() == focus
                      and self._settings_values() == submitted)
        previous_scale = getattr(self, '_follow_system_scale', False)
        self._present_playback_settings(result.playback, submitted=submitted)
        self._sync_save_controls()
        if result.page is not None:
            if page_version == self._page_edit_version:
                self._present_page_text(result.page + 1)
            self._present_layout(result.layout_changed, submitted_grid=submitted['row_col'])
        self._apply_display_scale(enabled=submitted['follow_system_scale'])
        self._fit_toolbar_rows()
        if previous_scale != self._follow_system_scale:
            # Repaint cached pixels as well as newly produced pages.
            current_image = getattr(self, 'show_bmp_in_panel', None)
            if current_image is not None:
                self.display_bitmap(self.session.video_mode, current_image)
        if result.page is not None:
            if result.request_frame:
                self.show_img(preserve_text_value=True, submitted=True)
            # Same-page Refresh may reuse an already painted bitmap and omit
            # delivery callbacks; fit it only if it belongs to this context.
            displayed = self.session.current_page_displayed()
            if displayed:
                self._consume_auto_window_fit(result.page, getattr(self, '_last_display_logical_size', self.img_size))
        self.update_status_bar_for_current_page()
        if move_focus:
            self._blur_settings_field()

    def one_dir_mul_img(self, event):
        if self.session.input_video_mode:
            return self.video_dialogs.select_video(0, asynchronous=event is not None)

        locations = self.session.picker_locations
        dlg = wx.DirDialog(self, tr("Choose input dir"), locations.initial('open', 0, False),
                           wx.DD_DEFAULT_STYLE | wx.DD_DIR_MUST_EXIST)

        try:
            if dlg.ShowModal() != wx.ID_OK:
                self._cancel_source_input(0)
                return False
            path = dlg.GetPath()
            locations.remember('open', path, 0, False)
            return self._open_input([path], 0, video=False, asynchronous=event is not None)
        finally:
            dlg.Destroy()

    def _file_list_dialog(self, label, purpose, mode, video):
        lists, all_files = tr('Image/Video File List'), tr('All files')
        wildcard = f'{lists} (*.txt;*.csv)|*.txt;*.csv|{all_files} (*.*)|*.*'
        directory = self.session.picker_locations.initial(purpose, mode, video)
        return wx.FileDialog(self, tr(label), defaultDir=directory,
                             wildcard=wildcard, style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST)

    def onefilelist(self, event=None):
        video = self.session.input_video_mode
        dlg = self._file_list_dialog("Choose the File List", 'open', 3, video)
        try:
            if dlg.ShowModal() != wx.ID_OK:
                self._cancel_source_input(3)
                return False
            path = dlg.GetPath()
        finally:
            dlg.Destroy()
        self.session.picker_locations.remember('open', path, 3, video)
        return self._open_input([path], 3, video=video, asynchronous=event is not None)

    def input_flist_parallel_manual(self, event):
        video = self.session.input_video_mode
        dlg = self._file_list_dialog("Choose the File List", 'parallel-list', 2, video)
        try:
            if dlg.ShowModal() != wx.ID_OK:
                self._cancel_source_input(2)
                return False
            listing = Path(dlg.GetPath())
        finally:
            dlg.Destroy()
        self.session.picker_locations.remember('parallel-list', listing, 2, video)
        return self._open_input([], 2, video=video,
                                asynchronous=event is not None, parallel_list=listing)

    def save_flist_parallel_manual(self, event):
        try:
            self.session.handle({'action': 'save-parallel-list', 'directory': self.out_path_str})
        except (OSError, ValueError, TypeError) as error:
            self._present_command_error(error)
        else:
            self.update_status_bar_for_current_page()

    def out_path(self, event):
        path = self._choose_output_directory()
        if path:
            self._set_output_directory(path)
        return path

    def _choose_output_directory(self):
        locations = self.session.picker_locations
        directory = locations.initial('output', preferred=self.out_path_str)
        dlg = wx.DirDialog(self, tr("Choose output dir"), directory,
                           wx.DD_DEFAULT_STYLE | wx.DD_DIR_MUST_EXIST)

        try:
            if dlg.ShowModal() == wx.ID_OK:
                path = dlg.GetPath()
                locations.remember('output', path)
                return path
        finally:
            dlg.Destroy()
        return None

    def _present_box_edit(self, result):
        if result.changed:
            if result.box_position is not None:
                self.box_position.SetSelection(result.box_position)
            if result.manual_colour:
                self.checkBox_auto_draw_color.SetValue(False)
            self.show_img(submitted=True)

    def delete_box(self, event):
        selected = self.select_img_box.Value
        result = self.session.delete_canvas_boxes(selected_only=selected)
        self._present_box_edit(result)

    def _move_view(self, dx, dy):
        accelerated = self.accelerated_canvas
        if self.select_img_box.Value:
            if self.session.move_canvas_box(dx, dy, accelerated=accelerated):
                self.show_img(submitted=True)
        else:
            speed = self.session.canvas_move_step(accelerated)
            viewport = self.scrolledWindow_img
            x, y = viewport.GetViewStart()
            viewport.Scroll(max(0, x + dx * speed), max(0, y + dy * speed))

    def up_img(self, event):
        self._move_view(0, -1)

    def down_img(self, event):
        self._move_view(0, 1)

    def right_img(self, event):
        self._move_view(1, 0)

    def left_img(self, event):
        self._move_view(-1, 0)

    def _cancel_canvas_drag(self, event=None):
        self.start_flag = 0
        capture, self._drag_capture = self._drag_capture, None
        if capture is not None:
            canvas, overlay = capture
            overlay.Reset()
            if canvas and not canvas.IsBeingDeleted():
                if canvas.HasCapture():
                    canvas.ReleaseMouse()
                canvas.Refresh(False)

    def _paint_canvas_outline(self, x, y):
        if self._drag_capture is None:
            return
        canvas, overlay = self._drag_capture
        viewport = self.scrolledWindow_img
        visible = wx.Rect(canvas.ScreenToClient(viewport.ClientToScreen((0, 0))),
                          viewport.GetClientSize()).Intersect(canvas.GetClientRect())
        if visible.IsEmpty():
            return
        scale = getattr(canvas, 'display_scale', 1)
        origin = canvas.image_origin() if isinstance(canvas, TiledImageCanvas) else wx.Point(0, 0)
        left, right = sorted((round(self.x_0 * scale), round(x * scale)))
        top, bottom = sorted((round(self.y_0 * scale), round(y * scale)))
        dc = wx.ClientDC(canvas)
        if not dc.IsOk():
            return
        layer = wx.DCOverlay(overlay, dc, visible.x, visible.y, visible.width, visible.height)
        layer.Clear()
        dc.SetPen(wx.Pen(wx.Colour(0, 255, 255), canvas.FromDIP(2)))
        dc.SetBrush(wx.TRANSPARENT_BRUSH)
        dc.DrawRectangle(left - origin.x, top - origin.y, right - left, bottom - top)

    def img_left_click(self, event):
        if self.session.replacing_input:
            return
        if not (self.indextablegui or self.aboutgui):
            # StaticBitmap is not focusable on every platform.
            self.scrolledWindow_img.SetFocus()

        self._cancel_canvas_drag()
        if not self.session.canvas_has_geometry:
            return
        x, y = event.GetPosition()
        tool = ('rotate' if self.rotation.Value else 'flip' if self.flip.Value
                else 'magnifier' if self.magnifier.Value else None)
        try:
            press = self._press_canvas(x, y, tool=tool)
        except (OSError, IndexError, ValueError) as error:
            self._present_command_error(error)
            return
        if press['drawing']:
            self.x_0, self.y_0 = x, y
            self._drag_canvas_revision = press['revision']
            self.start_flag = 1
            canvas = getattr(self, 'img_last', None)
            if canvas and canvas.IsShownOnScreen() and wx.Window.GetCapture() is None:
                canvas.CaptureMouse()
                self._drag_capture = canvas, wx.Overlay()
        elif press['edit']:
            self.show_img(submitted=True)

    def _press_canvas(self, x, y, *, tool=None, context=False):
        was_playing = self.session.playing
        try:
            result = self.session.press_canvas(x, y, select_box=self.select_img_box.Value, tool=tool, context=context)
        finally:
            self._show_canvas_pause(was_playing)
        if result is not None and result['grid'] is not None:
            self.update_status_bar_for_current_page()
        return result

    def _show_canvas_pause(self, was_playing):
        if was_playing and not self.session.playing:
            self._sync_page_presentation()

    def img_left_dclick(self, event):
        self._cancel_canvas_drag()
        self._present_box_edit(self.session.delete_canvas_boxes(
            double_click=True, select_box=self.select_img_box.Value))

    def img_left_move(self, event):
        # show mouse position
        if not hasattr(self, "show_bmp_in_panel") or self.show_bmp_in_panel is None:
            return
        if not self.session.canvas_has_geometry:
            return
        x, y = event.GetPosition()
        if self.start_flag:
            self._paint_canvas_outline(x, y)
        w, h = self.show_bmp_in_panel.size
        px = max(0, min(x, w - 1))
        py = max(0, min(y, h - 1))
        xy_grid = self.session.canvas_origin_at(px, py)
        try:
            RGBA = self.show_bmp_in_panel.getpixel((px, py))
        except Exception:
            RGBA = (-1, -1, -1, -1)
        x = px-xy_grid[0]
        y = py-xy_grid[1]
        self.SetStatusText_([str(x)+","+str(y)+"/"+str(RGBA), "-1", "-1", "-1"])

    def _clear_canvas_hover(self, event):
        text, tip = self.session.status_fields(tr)[0]
        self.SetStatusText_([text, "-1", "-1", "-1"])
        self._status_field_tooltips[0] = tip
        event.Skip()

    def img_left_release(self, event):
        if not self.start_flag:
            return
        self._cancel_canvas_drag()
        if self.session.replacing_input:
            return
        x, y = event.GetPosition()
        was_playing = self.session.playing
        if self.session.commit_canvas_drag(
            self.x_0, self.y_0, x, y, revision=self._drag_canvas_revision,
            colour=tuple(self.colourPicker_draw.GetColour()),
        ):
            self._show_canvas_pause(was_playing)
            self.show_img(submitted=True)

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
                visible = wx.Rect(canvas.ClientToScreen((0, 0)), canvas.GetClientSize())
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

    def img_wheel(self, event):
        if self.start_flag:
            return
        rotation = event.GetWheelRotation()
        if not rotation:
            return
        if event.ControlDown() or event.CmdDown():
            if self.magnifier.Value:
                self.refresh(event, zoom_direction=1 if rotation > 0 else -1)
            return
        if event.ShiftDown() or event.GetWheelAxis() == wx.MOUSE_WHEEL_HORIZONTAL:
            move = self.left_img if rotation > 0 else self.right_img
        else:
            move = self.up_img if rotation > 0 else self.down_img
        move(event)

    def _toggle_canvas_tool(self, control, cursor):
        self._cancel_canvas_drag()
        if control.Value:
            for other in (self.magnifier, self.rotation, self.flip):
                if other is not control:
                    other.SetValue(False)
        self._canvas_cursor = cursor if control.Value else wx.NullCursor
        canvas = getattr(self, 'img_last', None)
        if canvas:
            canvas.SetCursor(self._canvas_cursor)

    def magnifier_fc(self, event):
        self._toggle_canvas_tool(self.magnifier, wx.Cursor(wx.CURSOR_CROSS))

    def rotation_fc(self, event):
        self._toggle_canvas_tool(self.rotation, wx.Cursor(wx.CURSOR_POINT_RIGHT))

    def flip_fc(self, event):
        image = wx.Image(get_resource_path('images/flip_cursor.png'), wx.BITMAP_TYPE_PNG)
        self._toggle_canvas_tool(self.flip, wx.Cursor(image))

    def _present_layout(self, changed, *, submitted_grid=None):
        row_col = None
        if submitted_grid is None or submitted_grid == self.row_col.Value:
            row_col = self.session.resolved_grid_setting(self.row_col.Value)
        if row_col is not None:
            self.row_col.ChangeValue(row_col)
        if changed and self.session.waiting_for_page:
            self.play_timer.Stop()
            self._cancel_pending_frame_wait()

    def show_img(self, preserve_text_value=False, *, submitted=False):
        if self.session.replacing_input:
            return
        if not self.session.layout_ready:
            return
        self._setup_img_panel()

        total = self._present_navigation(preserve_text_value)
        if total <= 0:
            self.SetStatusText_(["-1", "-1", "No images", "-1"])
            return
        waiting_for_video = self.session.request_current_pixels(submitted=submitted)
        if waiting_for_video and self.session.playing:
            self._schedule_frame_wait()
        else:
            self._cancel_pending_frame_wait()
        self._sync_page_presentation()

    def _present_navigation(self, preserve_text_value=False):
        page, total = self.session.navigation_state()
        video = self.session.video_mode
        batch = page - 1
        if video or total:
            self.slider_img.SetRange(1, max(1, total))
            if self.slider_img.GetValue() != batch + 1:
                self.slider_img.SetValue(batch + 1)
            if not preserve_text_value and not self._page_text_edited and self.slider_value.GetValue() != str(page):
                self.slider_value.ChangeValue(str(page))
            self._set_page_total_label(max(1, total))
        return total

    def _paint_current_page(self, _batch, original, drawable, rgba):
        self.display_bitmap(self.session.video_mode, drawable, prepared_rgba=rgba)
        self.show_bmp_in_panel, self.img_size = original, original.size

    def _on_page_presentation_changed(self):
        if self._is_closing:
            return
        if not self.session.waiting_for_page:
            self._cancel_pending_frame_wait()
        if self.session.current_page_displayed():
            self._present_navigation()
            batch = self.session.presented_batch
            self._consume_auto_window_fit(batch, getattr(self, '_last_display_logical_size', self.img_size))
        self._sync_page_presentation()
        self._refresh_power_tooltip()

    def display_bitmap(self, video_mode, pil_img, prepared_rgba=None):
        if pil_img is None:
            return
        self._cancel_canvas_drag()

        # Display the full canvas, including configured blank layout slots.
        # Source selection and index coordinates use this same canvas origin.
        logical_w, logical_h = pil_img.size
        # Convert physical pixels to wx client units, including Retina displays.
        scale = (self.GetDPIScaleFactor() if getattr(self, '_follow_system_scale', False) else 1.0) / self.GetContentScaleFactor()
        logical_size = wx.Size(max(1, round(logical_w*scale)), max(1, round(logical_h*scale)))

        # ★ 判断尺寸是否变化，不变则跳过整个 sizer/layout 重建
        last_size = getattr(self, "_last_display_logical_size", None)
        size_changed = (last_size != logical_size)
        # MSW StaticBitmap scales its bitmap bundle for monitor DPI, even
        # when the child itself is sized in physical pixels. Draw explicitly
        # so the native control cannot enlarge and centre-crop the canvas.
        tiled=(scale != 1 or tiled_display(pil_img.size)
               or (wx.Platform == '__WXMSW__' and self.GetDPIScaleFactor() != 1))
        bmp=None
        if not tiled:
            try:
                bmp = _canvas_bitmap(pil_img, prepared_rgba)
                tiled=not bmp.IsOk()
            except (RuntimeError,MemoryError):
                tiled=True
        self._last_display_logical_size = logical_size
        frozen = False
        try:
            if size_changed:
                self.scrolledWindow_img.Freeze()
                frozen = True
        except Exception:
            pass

        viewport_backed=tiled and max(logical_size)>32767
        if viewport_backed:
            sizer=self.scrolledWindow_img.GetSizer()
            if sizer is not None:
                self._image_native_sizer=sizer
                self.scrolledWindow_img.SetSizer(None,deleteOld=False)
        elif self.scrolledWindow_img.GetSizer() is None:
            self.scrolledWindow_img.SetSizer(self._image_native_sizer)
        self._set_placeholder_visible(False)

        previous=getattr(self,'img_last',None)
        if (previous and isinstance(previous,TiledImageCanvas)==tiled
                and getattr(previous,'viewport_backed',False)==viewport_backed
                and getattr(previous,'display_scale',1)==scale):
            if tiled:previous.SetImage(pil_img)
            else:previous.SetBitmap(bmp)
        else:
            if previous:
                if hasattr(self,'img_panel_sizer'):self.img_panel_sizer.Detach(previous)
                previous.Destroy()
            self.img_last = (TiledImageCanvas(self.scrolledWindow_img if viewport_backed else self.img_panel,self.scrolledWindow_img,pil_img,scale)
                             if tiled else wx.StaticBitmap(self.img_panel,bitmap=bmp))
            size_changed = True  # 新控件必须走一次完整 layout
        self._ensure_img_bindings()

        if size_changed:
            if viewport_backed:
                self.img_panel.Hide()
                if hasattr(self,'img_panel_sizer'):self.img_panel_sizer.Clear(False)
                self.img_last.SetMinSize((1,1))
            else:
                self.img_panel.Show()
                # 只在尺寸变化时才重建 sizer 和 layout
                if not hasattr(self, "img_panel_sizer"):
                    self.img_panel_sizer = wx.BoxSizer(wx.VERTICAL)
                    self.img_panel.SetSizer(self.img_panel_sizer)
                else:
                    try:
                        self.img_panel_sizer.Clear(False)
                    except Exception:
                        pass
                self.img_panel_sizer.Add(self.img_last, 0, wx.ALIGN_LEFT | wx.ALIGN_TOP, 0)

                self.img_last.SetPosition((0, 0))
                self.img_last.SetSize(logical_size)
                self.img_last.SetMinSize(logical_size)

                self.img_panel.SetPosition((0, 0))
                self.img_panel.SetSize(logical_size)
                self.img_panel.SetMinSize(logical_size)

                self.img_panel.Layout()

            self.scrolledWindow_img.Layout()
            self.scrolledWindow_img.SetVirtualSize(logical_size)
            self.scrolledWindow_img.Scroll(0, 0)
            if viewport_backed:self.img_last._sync_viewport()


        try:
            if frozen:
                self.scrolledWindow_img.Thaw()
        except Exception:
            pass
        # ★ 删除 Refresh()：Thaw() 本身触发延迟重绘，再调 Refresh() 造成第二次绘制
        # ★ 删除 CallAfter(Scroll, 0,0)：show_img 里已有此调用，不需要在这里重复

    def _consume_auto_window_fit(self, batch, size):
        ticket = self.session.window_fit_ticket(batch)
        if ticket is None or ticket == getattr(self, '_last_fit_ticket', None) or min(size) <= 0:
            return
        self._last_fit_ticket = ticket
        width, height = map(int, size)

        def apply():
            if not self._is_closing and ticket == self.session.window_fit_ticket(batch):
                self.auto_layout(fit_image=(width, height))

        wx.CallAfter(apply)

    def auto_layout(self, frame_resize=False, fit_image=None):
        # Keep the original FBP geometry and explicit viewport sizing. Only a
        # Refresh delivery (or an explicit call) fits; resize events lay out.
        if not hasattr(self,'width_setting') or getattr(self,'_auto_layout_busy',False):return
        self._auto_layout_busy=True
        try:
            if not frame_resize and (fit_image is not None or self.auto_layout_check.Value):
                image=fit_image if fit_image is not None else self.img_size
                if min(image)>0 and not self.IsIconized() and wx.Display.GetCount():
                    display=wx.Display.GetFromWindow(self)
                    area=wx.Display(0 if display==wx.NOT_FOUND else display).GetClientArea()
                    client = self.GetClientSize()
                    outer = self.GetSize()
                    viewport = self.scrolledWindow_img.GetSize()
                    decoration_width = max(0, outer.width - client.width)
                    decoration_height = max(0, outer.height - client.height)
                    # Use the laid-out client area outside the image viewport.
                    minimum = self.FromDIP(wx.Size(*FIT_WINDOW_MINIMUM))
                    width = min(area.width, max(minimum.width, int(image[0]) + max(0, client.width - viewport.width)
                                                + decoration_width))
                    height = min(area.height, max(minimum.height, int(image[1]) + max(0, client.height - viewport.height)
                                                  + decoration_height))
                    position=self.GetPosition()
                    x=max(area.x,min(position.x,area.GetRight()-width+1))
                    y=max(area.y,min(position.y,area.GetBottom()-height+1))
                    if self.IsMaximized():self.Maximize(False)
                    target=wx.Rect(x,y,width,height)
                    if self.GetRect()!=target:self.SetSize(target)
            self.init_min_size()
            self.Layout()
            self._apply_sidebar_width()
            canvas=getattr(self,'img_last',None)
            if isinstance(canvas,TiledImageCanvas) and canvas.viewport_backed:
                # Its native window is only a viewport, not the virtual canvas.
                self.scrolledWindow_img.SetVirtualSize(canvas.image.size)
            else:self.scrolledWindow_img.FitInside()
            self.scrolledWindow_set.FitInside()
            self.Layout()
        finally:self._auto_layout_busy=False

    def init_min_size(self):
        # Only true lower bounds belong here; current widths must not become
        # minimum widths that fight native splitter dragging.
        minimum=self.FromDIP(wx.Size(80,50))
        self.scrolledWindow_set.SetMinSize(minimum)
        self.scrolledWindow_img.SetMinSize(minimum)

    def split_sash_pos_changing(self, event):
        self._sidebar_sash_changing(event)

    def split_sash_pos_changed(self, event):
        self._sidebar_sash_changed(event)

    def about_gui(self, event, update=False, new_version=None):
        if update:
            self._available_update = new_version
        if self.aboutgui:
            if update:
                self.aboutgui.show_available_update(new_version)
            else:
                self.aboutgui.Raise()
                self.aboutgui.close_button.SetFocus()
            return
        self.aboutgui = About(self, self.version, update=bool(self._available_update),
                              new_version=self._available_update)
        self.aboutgui.Show(True)
        self.aboutgui.close_button.SetFocus()

    def index_table_gui(self, event):
        if self.indextablegui:
            self.indextablegui.Raise()
            self.indextablegui.m_search_txt.SetFocus()
            return
        try:
            available = self.session.can_open_index()
        except ValueError as error:
            self._present_command_error(error)
            return
        if not available:
            self.update_status_bar_for_current_page()
            return
        catalog = self.session.index_catalog
        self.indextablegui = IndexTable(self, catalog(), lambda: self.out_path_str, refresh=catalog,
            on_jump_row=self._jump_to_index_row, on_locate=self.session.index_location,
            validate_context=self.session.validate_index_context, search_index=self.session.search_index,
            auto_export=self.session.auto_export_index(self.out_path_str),
            export_workbook=self.session.export_index_workbook, export_dataset=self.session.export_dataset_index,
            picker_locations=self.session.picker_locations)
        self.indextablegui.m_search_txt.SetFocus()

    def title_down_up_fc(self, event):
        if self.title_down_up.Value:
            self.title_down_up.SetLabel(tr('Above'))
        else:
            self.title_down_up.SetLabel(tr('Below'))

    def _sync_title_controls(self):
        # SetValue during configuration restoration emits no checkbox event.
        # This only updates editability; render settings still apply on Refresh.
        self.title_down_up_fc(None)
        enabled=not self.title_auto.GetValue()
        for control in (self.title_down_up,self.title_show_parent,self.title_show_name,
                        self.title_show_suffix,self.title_show_prefix,self.title_position,self.title_exif,
                        self.rename,self.rename_edit_txt):
            control.Enable(enabled)

    def title_auto_fc(self, event):
        self._sync_title_controls()

    def select_img_box_func(self, event):
        self.session.set_canvas_box_selection(self.select_img_box.Value, reset=True)
        self.update_status_bar_for_current_page()
        event.Skip()

    def draw_color_change(self, event):
        self._present_box_edit(self.session.recolour_canvas_box(
            tuple(self.colourPicker_draw.GetColour()), select_box=self.select_img_box.Value))
        event.Skip()

    def hidden(self, event):
        if self.hidden_flag == 0:
            self._hide_power_tooltip()
            self.scrolledWindow_img.SetFocus()
        self.Freeze()
        try:
            if self.hidden_flag == 0:
                # Hide native separator windows explicitly before hiding their
                # parent: some Windows themes leave their old pixels visible.
                self.playback_toolbar_panel.GetSizer().ShowItems(False)
                self.playback_toolbar_panel.Hide()
                self.scrolledWindow_set.Sizer.ShowItems(False)
                self.width_setting_ = self.width_setting
                self.width_setting = 0
                self.hidden_flag = 1
            else:
                self.playback_toolbar_panel.GetSizer().ShowItems(True)
                self.playback_toolbar_panel.Show()
                self.scrolledWindow_set.Sizer.ShowItems(True)
                self.width_setting = self.width_setting_
                self.hidden_flag = 0
            self.scrolledWindow_set.FitInside()
            self.auto_layout(frame_resize=True)
        finally:
            self.Thaw()
        # Repaint the vacated toolbar and the expanded image viewport.
        self.Refresh(True)
        self.viewer_container_panel.Refresh(True)
        self.scrolledWindow_img.Refresh(True)

    def _bind_settings_wheel_guard(self):
        # Controls that should handle the wheel event.
        swallow_types = (wx.Choice, wx.ComboBox, wx.SpinCtrl, wx.SpinCtrlDouble)

        # Reroute wheel events back to the settings scrolled window.
        def reroute_wheel(event):
            clone = event.Clone()
            clone.SetEventObject(self.scrolledWindow_set)
            clone.ResumePropagation(wx.EVENT_PROPAGATE_MAX)
            self.scrolledWindow_set.GetEventHandler().ProcessEvent(clone)

        # Recursively bind wheel rerouting on relevant child controls.
        def walk(win):
            for child in win.GetChildren():
                if isinstance(child, swallow_types):
                    child.Bind(wx.EVT_MOUSEWHEEL, reroute_wheel)
                if child.GetChildren():
                    walk(child)

        walk(self.scrolledWindow_set)


    def _show_algorithm_message(self, title, message, icon):
        with wx.MessageDialog(self, message, tr(title), wx.OK | icon) as dialog:
            dialog.SetOKLabel(tr('Close'))
            dialog.ShowModal()

    def add_custom_algorithm(self, event):
        path = self.addfunc.GetValue().strip()
        if not path:
            event.Skip()
            return
        try:
            result = self.session.algorithms({'action': 'add', 'path': path})
        except (OSError, ValueError, RuntimeError) as error:
            self._show_algorithm_message('Add Failed',
                                         tr('Failed to add algorithm: {exc}').format(exc=tr(str(error))),
                                         wx.ICON_ERROR)
            return
        self.addfunc.ChangeValue("")
        self._present_algorithm_registry(result)
        name = result['names'][result['selection']]
        self._show_algorithm_message('Add Success',
                                     tr("Algorithm '{algorithm_name}' added successfully!").format(algorithm_name=name),
                                     wx.ICON_INFORMATION)

    def remove_custom_algorithm(self, event):
        name = self.customfunc_choice.GetStringSelection()
        if not name:
            self._show_algorithm_message('No Algorithm Selected',
                                         tr('Please select an algorithm to remove first!'), wx.ICON_WARNING)
            return
        question = tr("Are you sure you want to remove algorithm '{selected_algorithm}'?").format(selected_algorithm=name)
        if not confirm_viewer_action(self, 'Confirm Removal', question, 'Remove'):
            return

        try:
            result = self.session.algorithms({'action': 'remove', 'name': name})
        except (OSError, ValueError, RuntimeError) as error:
            self._show_algorithm_message('Remove Failed',
                                         tr('Failed to remove algorithm: {exc}').format(exc=tr(str(error))),
                                         wx.ICON_ERROR)
            return
        self._present_algorithm_registry(result)
        self._show_algorithm_message('Remove Success',
                                     tr("Algorithm '{selected_algorithm}' removed successfully!").format(selected_algorithm=name),
                                     wx.ICON_INFORMATION)

    def _present_algorithm_registry(self, result):
        self.customfunc_choice.SetItems(result['names'])
        self.customfunc_choice.SetSelection(result['selection'])
        if result['redraw']:
            self.show_img(submitted=True)

    def refresh_algorithm_list(self):
        current = self.customfunc_choice.GetStringSelection()
        names = self.session.algorithms({})
        selection = names.index(current) if current in names else 0 if names else -1
        self._present_algorithm_registry({'names': names, 'selection': selection, 'redraw': False})

    def on_show_all_func_changed(self, event):
        self._stage_view_control('show_all_func')

    def on_show_custom_func_changed(self, event):
        self._stage_view_control('show_custom_func')

    def next_img(self, event):
        self._step_page(1)

    def _step_page(self, direction):
        if self.session.advance(direction):
            self._page_edit_version += 1
            self.show_img(submitted=True)

    def _setup_img_panel(self):
        # Prevent white-background flicker during repaint
        if getattr(self, "_img_panel_ready", False):
            return
        pnl = self.img_panel
        pnl.SetBackgroundStyle(wx.BG_STYLE_PAINT)
        pnl.SetDoubleBuffered(True)
        pnl.Bind(wx.EVT_ERASE_BACKGROUND, lambda e: None)
        self._img_panel_ready = True

    def _set_placeholder_visible(self, visible: bool):
        if not hasattr(self, "empty_view_hint") or not self.empty_view_hint:
            return
        if getattr(self, '_placeholder_visible', None) == bool(visible):
            return
        try:
            if visible:
                self.empty_view_hint.Show()
            else:
                self.empty_view_hint.Hide()
            sizer=self.scrolledWindow_img.GetSizer()
            if sizer is not None:sizer.Layout()
            self.scrolledWindow_img.Layout()
            self._placeholder_visible = bool(visible)
        except Exception:
            pass

    def _reset_image_view_origin(self):
        try:
            self.scrolledWindow_img.Scroll(0, 0)
        except Exception:
            pass

    def _ensure_img_bindings(self):
        if not getattr(self, "img_last", None):
            return
        if getattr(self, '_img_bindings_target', None) is self.img_last:
            return
        bind_mouse=(self.img_last.bind_image_mouse if isinstance(self.img_last,TiledImageCanvas)
                    else self.img_last.Bind)
        bind_mouse(wx.EVT_LEFT_DOWN, self.img_left_click)
        bind_mouse(wx.EVT_LEFT_DCLICK, self.img_left_dclick)
        bind_mouse(wx.EVT_MOTION, self.img_left_move)
        self.img_last.Bind(wx.EVT_LEAVE_WINDOW, self._clear_canvas_hover)
        self.img_last.Bind(wx.EVT_MOUSE_CAPTURE_LOST, self._cancel_canvas_drag)
        bind_mouse(wx.EVT_LEFT_UP, self.img_left_release)
        bind_mouse(wx.EVT_MOUSEWHEEL, self.img_wheel)
        self.img_last.SetCursor(getattr(self, '_canvas_cursor', wx.NullCursor))
        self._img_bindings_target = self.img_last

    def disable_accel(self, event):
        self._set_accelerator_focus(event.GetEventObject())
        event.Skip()

    def enable_accel(self, event):
        # Wait until focus has reached its destination: moving between two
        # editors must never restore navigation shortcuts in the second one.
        wx.CallAfter(self._sync_accelerator_focus)
        event.Skip()
