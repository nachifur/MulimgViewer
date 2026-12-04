"""Native application lifecycle."""
import wx

from .ui.main import MulimgViewer
from ..src.config_values import SessionProfile
from ..src.utils import get_resource_path, startup_image_source


class MainAPP(wx.App):
    def __init__(self, file_name=None, *, session_profile=None):
        self.file_name = file_name
        self.session_profile = session_profile
        super().__init__()

    def OnInit(self):
        input_path = startup_image_source(self.file_name)
        profile = self.session_profile or SessionProfile.for_application(get_resource_path('configs'))
        frame = MulimgViewer(None, default_path=input_path, session_profile=profile)
        frame.Show()
        self.SetTopWindow(frame)
        return True
