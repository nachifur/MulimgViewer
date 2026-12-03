"""Ordered parallel-source selection; FBP owns the window layout."""
import wx
from ..layouts.source_selection_gui import PathSelectFrameGui
from ..localization import bind_window, tr
from ....src.utils import PickerLocations, get_resource_path
from ....src.viewer_session import ViewerSession


class PathSelectFrame(PathSelectFrameGui):
    def __init__(self, parent, *, video, paths, open_sources, on_dismiss=None, on_cancel=None,
                 picker_locations=None):
        super().__init__(parent)
        self.video = video
        self.open_sources = open_sources
        self.on_dismiss = on_dismiss
        self.cancel_selection = on_cancel
        self.picker_locations = picker_locations or PickerLocations()
        self._finalizing = False
        self._source_error = None
        self.SetMinSize(self.FromDIP(wx.Size(440, 320)))
        self.SetIcon(wx.Icon(get_resource_path("mulimgviewer.png"), wx.BITMAP_TYPE_PNG))
        self.apply_button.SetDefault()
        self.Bind(wx.EVT_CLOSE, self._on_close)
        shortcuts = (
            (wx.ACCEL_CTRL, wx.WXK_RETURN, self.apply_button, self.on_apply),
            (wx.ACCEL_NORMAL, wx.WXK_ESCAPE, self.cancel_button, self.on_cancel),
            (wx.ACCEL_CTRL | wx.ACCEL_SHIFT, wx.WXK_DELETE, self.button_clear_all, self.clear_all_path),
            (wx.ACCEL_CTRL | wx.ACCEL_SHIFT, wx.WXK_BACK, self.button_clear_last, self.clear_last_path),
        )
        self._selection_accelerators = [(flags, key, control.GetId()) for flags, key, control, _ in shortcuts]
        self.SetAcceleratorTable(wx.AcceleratorTable(self._selection_accelerators))
        for _, _, control, handler in shortcuts:
            self.Bind(wx.EVT_MENU, handler, id=control.GetId())
        self._sync_mode()
        self.refresh_txt(paths)
        bind_window(self)

    def _refresh_language(self):
        self._sync_mode()
        self._update_actions()

    def _sync_mode(self):
        video = self.video
        self.SetTitle(tr("Parallel video sources" if video else "Parallel image folders"))
        self._set_source_hint()
        self.browse_button.SetLabel(tr("Add videos..." if video else "Add folders..."))
        self.Layout()

    def _paths(self):
        return ViewerSession.parse_parallel_paths(self.paths_text.GetValue())

    def _update_actions(self):
        if not hasattr(self, 'source_count'):
            return
        count = len(self._paths())
        self.source_count.SetLabel(tr("{count} source" if count == 1 else "{count} sources").format(count=count))
        for control in (self.apply_button, self.button_clear_last, self.button_clear_all):
            control.Enable(count > 0)

    def _set_source_hint(self):
        media = "video" if self.video else "folder"
        self.source_hint.SetLabel(tr(self._source_error or f"One {media} per line, in display order."))
        self.Layout()

    def on_paths_changed(self, event):
        self._source_error = None
        self._update_actions()
        self._set_source_hint()
        event.Skip()

    def refresh_txt(self, input_path=None):
        paths = [str(path) for path in (input_path or []) if path]
        self.paths_text.SetValue("\n".join(paths) + ("\n" if paths else ""))
        self._update_actions()

    def on_apply(self, event):
        if self._finalizing:
            return
        paths = self._paths()
        if not paths:
            return
        self._finalizing = True
        self._source_error = None
        self._set_source_hint()
        self.Disable()

        def completed(success, message=None):
            if not self or self.IsBeingDeleted():
                return
            self._finalizing = False
            if success:
                self._dismiss()
            else:
                self.Enable()
                self._source_error = message or "Cannot open sources; check the main status bar."
                self._set_source_hint()

        self.open_sources(paths, completed)

    def _dismiss(self):
        if self.on_dismiss is not None:
            self.on_dismiss()
        self.Destroy()

    def on_cancel(self, event):
        if not self._finalizing:
            if self.cancel_selection is not None:
                self.cancel_selection()
            self._dismiss()

    def on_browse(self, event):
        self._sync_mode()
        video = self.video
        directory = self.picker_locations.initial('manual', 2, video)
        if video:
            from ....src.video_source import VIDEO_EXTENSIONS
            extensions = ';'.join('*' + suffix for suffix in VIDEO_EXTENSIONS)
            wildcard = f"{tr('Video files')}|{extensions}|{tr('All files')} (*.*)|*.*"
            dialog = wx.FileDialog(self, tr("Add video sources"), directory,
                                   wildcard=wildcard, style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST | wx.FD_MULTIPLE)
        else:
            dialog = wx.DirDialog(self, tr("Add image folder"), directory,
                                  style=wx.DD_DEFAULT_STYLE | wx.DD_DIR_MUST_EXIST)
        try:
            if dialog.ShowModal() != wx.ID_OK:
                return
            paths = dialog.GetPaths() if video else [dialog.GetPath()]
            if paths:
                self.picker_locations.remember('manual', paths[0], 2, video)
                current = self._paths()
                for path in paths:
                    if path not in current:
                        current.append(path)
                self.refresh_txt(current)
        finally:
            dialog.Destroy()

    def _on_close(self, event):
        if not event.CanVeto():
            self._dismiss()
        elif self._finalizing:
            event.Veto()
        else:
            self.on_cancel(event)

    def clear_all_path(self, event):
        self.refresh_txt([])

    def clear_last_path(self, event):
        self.refresh_txt(self._paths()[:-1])


class ManualSourcesMixin:
    def one_dir_mul_dir_manual(self, event):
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
