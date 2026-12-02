"""Native pickers for the shared video pipeline."""
import wx

from ..src.localization import tr
from ..src.video_source import VIDEO_EXTENSIONS


class VideoSourceDialogs:
    def __init__(self, window):
        self.window = window

    def select_video(self, mode, *, asynchronous=False):
        window = self.window
        locations = window.session.picker_locations
        directory = locations.initial('open', mode, True)
        if mode == 1:
            dialog = wx.DirDialog(window, tr('Select folder containing videos'), directory)
        else:
            patterns = ';'.join('*' + ext for ext in VIDEO_EXTENSIONS)
            wildcard = f"{tr('Video files')}|{patterns}|{tr('All files')} (*.*)|*.*"
            dialog = wx.FileDialog(window, tr('Choose video file'), defaultDir=directory, wildcard=wildcard,
                                   style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST)
        try:
            if dialog.ShowModal() != wx.ID_OK:
                window._cancel_source_input(mode)
                return False
            paths = [dialog.GetPath()]
        finally:
            dialog.Destroy()
        locations.remember('open', paths[0], mode, True)
        return window._open_input(paths, mode, video=True, asynchronous=asynchronous)
