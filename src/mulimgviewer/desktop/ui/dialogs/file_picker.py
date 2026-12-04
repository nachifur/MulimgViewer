"""Native source, file-list and output-directory pickers."""
from pathlib import Path

import wx

from ....src.localization import tr
from ....src.source_drop import dropped_source
from ....src.video_source import VIDEO_EXTENSIONS


class SourceDropTarget(wx.FileDropTarget):
    def __init__(self, open_sources):
        super().__init__()
        self.open_sources = open_sources

    def OnDropFiles(self, x, y, filenames):
        return self.open_sources(filenames)


class FilePickerMixin:
    def _open_dropped_sources(self, paths):
        if self._is_closing:
            return False
        mode = self.choice_input_mode.GetSelection()
        video = self.video_mode.GetValue()
        try:
            mode, video, sources = dropped_source(paths, mode, video)
        except (OSError, ValueError, RuntimeError) as error:
            self.session.report_input_failure(
                tr('Unable to open input: {error}').format(error=tr(str(error))),
                mode=mode, video=video, path=', '.join(paths))
            self.update_status_bar_for_current_page()
            return False
        return self._open_input(sources, mode, video=video, asynchronous=True)

    def _select_video(self, mode, *, asynchronous=False):
        locations = self.session.picker_locations
        directory = locations.initial('open', mode, True)
        if mode == 1:
            dialog = wx.DirDialog(self, tr('Select folder containing videos'), directory)
        else:
            patterns = ';'.join('*' + ext for ext in VIDEO_EXTENSIONS)
            wildcard = f"{tr('Video files')}|{patterns}|{tr('All files')} (*.*)|*.*"
            dialog = wx.FileDialog(self, tr('Choose video file'), defaultDir=directory, wildcard=wildcard,
                                   style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST)
        try:
            if dialog.ShowModal() != wx.ID_OK:
                self._cancel_source_input(mode)
                return False
            paths = [dialog.GetPath()]
        finally:
            dialog.Destroy()
        locations.remember('open', paths[0], mode, True)
        return self._open_input(paths, mode, video=True, asynchronous=asynchronous)

    def one_dir_mul_dir_auto(self, event):
        if self.session.input_video_mode:
            return self._select_video(1, asynchronous=event is not None)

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

    def one_dir_mul_img(self, event):
        if self.session.input_video_mode:
            return self._select_video(0, asynchronous=event is not None)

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

    def out_path(self, event):
        path = self._choose_output_directory()
        if path:
            self._set_output_directory(path)
        return path

    def _choose_output_directory(self, *, preferred=None):
        locations = self.session.picker_locations
        directory = locations.initial('output', preferred=self.out_path_str if preferred is None else preferred)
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
