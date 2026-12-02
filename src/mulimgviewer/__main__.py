r"""This module can be called by
`python -m <https://docs.python.org/3/library/__main__.html>`_.
"""
import sys

from PIL import ImageFile, Image


ImageFile.LOAD_TRUNCATED_IMAGES = True
Image.MAX_IMAGE_PIXELS = None


def __getattr__(name):
    # Existing desktop integrations can still import the native application class.
    if name == "MainAPP":
        from .desktop import desktop_app
        return getattr(desktop_app, name)
    raise AttributeError(name)


def main():
    args = sys.argv[1:]
    browser_view = '--web' in args
    args = [arg for arg in args if arg != '--web']
    file_name = args[0] if args else None
    if browser_view:
        from .browser.browser_controls import BrowserSession
        from .browser.web_view import start
        from .src.config_values import SessionProfile
        from .src.utils import get_resource_path

        directory = get_resource_path('configs')
        profile = SessionProfile.for_application(directory)
        session = BrowserSession(configuration_directory=directory, session_profile=profile)
        def new_tab_session():
            return BrowserSession(configuration_directory=directory, session_profile=SessionProfile(profile.path))

        server = start(session, standalone=True, input_path=file_name, check_updates=True,
                       tab_session_factory=new_tab_session)
        try:
            server.wait_for_window()
        except KeyboardInterrupt:
            pass
        finally:
            try:
                server.shutdown()
                server.server_close()
            finally:
                if not session.is_closed:
                    session.close()
        return
    if sys.platform == 'win32':
        import ctypes
        try:
            ctypes.windll.user32.SetProcessDpiAwarenessContext(ctypes.c_void_p(-4))
        except AttributeError:
            ctypes.windll.user32.SetProcessDPIAware()
    from .desktop.desktop_app import MainAPP
    MainAPP(file_name).MainLoop()


if __name__ == '__main__':
    main()
