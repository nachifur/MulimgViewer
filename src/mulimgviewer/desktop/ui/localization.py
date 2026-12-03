"""Bind shared message catalogs to wx windows and their menus."""
from ...src import localization as messages
from ...src.localization import LANGUAGE_INFO, tr


def current_language():
    return messages.language


def bind_window(frame):
    """Capture only interface text. Never rewrite paths, edits, fonts or plugins."""
    import wx.adv
    bindings = []
    interface_messages = messages.catalog('zh_CN')

    def bind(source, setter):
        if source in interface_messages:
            bindings.append((source, setter))

    bind(frame.GetTitle(), frame.SetTitle)
    for name, control in vars(frame).items():
        if not isinstance(control, wx.Window):
            continue
        if isinstance(control, (wx.StaticText, wx.Button, wx.CheckBox, wx.adv.HyperlinkCtrl)):
            if not name.endswith("_pane_header"):
                bind(control.GetLabel(), control.SetLabel)
        elif isinstance(control, wx.Choice) and name not in ("customfunc_choice", "title_font"):
            for i, source in enumerate(control.GetStrings()):
                bind(source, lambda text, c=control, n=i: c.SetString(n, text))
        tip = control.GetToolTipText()
        if tip:
            bind(tip, control.SetToolTip)
            if name in ("cache_frames", "cache_multiplier"):
                control._cache_input_tip = tip

    def bind_menu(menu):
        for item in menu.GetMenuItems():
            label = item.GetItemLabel().partition("\t")[0]
            def set_label(text, item=item):
                _, sep, shortcut = item.GetItemLabel().partition("\t")
                item.SetItemLabel(text + sep + shortcut)
            bind(label, set_label)
            if item.GetSubMenu():
                bind_menu(item.GetSubMenu())

    bar = frame.GetMenuBar()
    if bar:
        for i in range(bar.GetMenuCount()):
            bind(bar.GetMenuLabel(i), lambda text, n=i: bar.SetMenuLabel(n, text))
            bind_menu(bar.GetMenu(i))
    frame._ui_translations = bindings
    apply_window(frame)


def apply_window(frame):
    for source, setter in frame._ui_translations:
        setter(tr(source))
    refresh = getattr(frame, "_refresh_language", None)
    if refresh:
        refresh()
    frame.Layout()


def set_language(code):
    import wx
    if not messages.set_language(code):
        return
    for frame in wx.GetTopLevelWindows():
        if hasattr(frame, "_ui_translations") and not frame.IsBeingDeleted():
            apply_window(frame)


def install_language_menu(frame):
    import wx
    def select(code):
        previous = current_language()
        set_language(code)
        try:
            with frame.session.configuration_feedback():
                frame._save_session_configuration()
        except (OSError, TypeError, ValueError) as error:
            set_language(previous)
            frame._present_command_error(error)
        else:
            frame.update_status_bar_for_current_page()

    menu = wx.Menu()
    frame._language_items = {}
    for code, (name, _) in LANGUAGE_INFO.items():
        item = menu.AppendRadioItem(wx.ID_ANY, name)
        frame._language_items[code] = item
        frame.Bind(wx.EVT_MENU, lambda event, selected=code: select(selected), item)
    bar = frame.main_menu_bar
    bar.Insert(bar.GetMenuCount() - 1, menu, "Language")
    bind_window(frame)
