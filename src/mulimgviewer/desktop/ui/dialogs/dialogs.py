"""Confirmation dialogs used by the desktop viewer."""
import wx

from .. import localization


def confirm_viewer_action(parent, title, message, action):
    tr = localization.tr
    with wx.Dialog(parent, title=tr(title), style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER) as dialog:
        content = wx.BoxSizer(wx.VERTICAL)
        padding = dialog.FromDIP(12)
        label = wx.StaticText(dialog, label=message)
        label.Wrap(dialog.FromDIP(420))
        content.Add(label, 1, wx.EXPAND | wx.ALL, padding)
        content.Add(dialog.CreateSeparatedButtonSizer(wx.OK | wx.CANCEL), 0, wx.EXPAND | wx.ALL, padding)
        dialog.FindWindow(wx.ID_OK).SetLabel(tr(action))
        cancel = dialog.FindWindow(wx.ID_CANCEL)
        cancel.SetLabel(tr('Cancel'))
        dialog.SetEscapeId(wx.ID_CANCEL)
        dialog.SetSizerAndFit(content)
        dialog.CentreOnParent()
        cancel.SetDefault()
        cancel.SetFocus()
        return dialog.ShowModal() == wx.ID_OK


def confirm_file_replacement(parent, path):
    message = localization.tr('Replace existing file {path}?').format(path=path)
    return confirm_viewer_action(parent, 'Export', message, 'Export')
