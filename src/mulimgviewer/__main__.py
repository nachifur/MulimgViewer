r"""This module can be called by
`python -m <https://docs.python.org/3/library/__main__.html>`_.
"""
import sys
import argparse

from PIL import ImageFile, Image


ImageFile.LOAD_TRUNCATED_IMAGES = True
Image.MAX_IMAGE_PIXELS = None


def __getattr__(name):
    # Existing desktop integrations can still import the native application class.
    if name == "MainAPP":
        from .desktop.app import MainAPP
        return MainAPP
    raise AttributeError(name)


def _desktop_fault_log():
    """Keep native crash traces available after a windowed process exits."""
    import faulthandler
    import os
    from pathlib import Path

    if faulthandler.is_enabled():
        return None
    try:
        directory = Path(os.environ.get('MULIMGVIEWER_PROFILE_DIR') or Path.home() / '.mulimgviewer')
        directory.mkdir(parents=True, exist_ok=True)
        stream = (directory / 'desktop-fault.log').open('ab')
        try:
            faulthandler.enable(file=stream)
        except Exception:
            stream.close()
            raise
        return stream
    except (OSError, RuntimeError):
        return None


def main():
    from .release_version import __version__
    parser = argparse.ArgumentParser(description='Compare images and videos in the desktop or browser interface.')
    parser.add_argument('--version', action='version', version=f'MulimgViewer {__version__}')
    parser.add_argument('--web', action='store_true', help='Open the browser interface in an application window')
    parser.add_argument('input', nargs='?', help='Image file or image directory to open')
    args = parser.parse_args()
    file_name = args.input
    if args.web:
        from .browser.browser_controls import BrowserSession
        from .browser.app import start
        from .src.config_values import SessionProfile
        from .src.utils import get_resource_path

        directory = get_resource_path('configs')
        profile = SessionProfile.for_application(directory)
        directory = profile.configuration_directory(directory)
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
    from .desktop.app import MainAPP
    log = _desktop_fault_log() if sys.platform == 'win32' else None
    try:
        MainAPP(file_name).MainLoop()
    finally:
        if log is not None:
            import faulthandler
            faulthandler.disable()
            log.close()


def main_web():
    if '--web' not in sys.argv:
        sys.argv.insert(1, '--web')
    main()


if __name__ == '__main__':
    main()
