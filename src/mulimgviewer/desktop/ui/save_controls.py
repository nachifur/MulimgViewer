"""Capture native save controls and deliver export progress on the wx event loop."""
import weakref

from ...src.export_controller import EXPORT_SETTINGS
from ...src.localization import tr


def cancel_current_save(viewer, event=None):
    viewer.client.command('cancel-save')
    viewer._present_export_feedback()


def start_save(viewer,event=None,*,selection_only=False,selection=None):
    """Capture wx values only here on the GUI thread, then submit pure work."""
    import wx
    if getattr(viewer,'_is_closing',False):return
    reference = weakref.ref(viewer)

    def deliver(text, final=False):
        def apply():
            owner = reference()
            if owner is not None and not owner._is_closing:
                owner._present_export_feedback()

        owner = reference()
        if owner is not None and not owner._is_closing:
            try:
                wx.CallAfter(apply)
            except (RuntimeError, AssertionError):
                pass  # wx application already exited.

    from .configuration import control_value
    settings = {name: control_value(name, viewer._config_controls[name]) for name in EXPORT_SETTINGS}
    result = viewer.client.command(
        'export-button', settings=settings, directory=viewer.out_path_str, output=viewer.choice_output.GetSelection(),
        selection=selection, selection_only=selection_only, export_notify=deliver,
        presented_revision=None if selection_only else viewer.session.revision)
    if result['decision'] == 'choose-directory':
        ticket = result['ticket']
        directory = None
        try:
            while not viewer._is_closing:
                directory = viewer._choose_output_directory(preferred=directory)
                if not directory:
                    break
                outcome = viewer.client.command('export-directory', ticket=ticket, directory=directory,
                                                export_notify=deliver)
                if outcome['started']:
                    viewer._set_output_directory(directory)
                if not outcome['retry']:
                    break
                viewer._present_export_feedback()
                message = viewer.session.export_feedback(tr)['text']
                wx.MessageBox(message, tr('Choose output dir'), wx.OK | wx.ICON_ERROR, viewer)
        finally:
            viewer.client.command('cancel-export-directory', ticket=ticket)
    viewer._present_export_feedback()
