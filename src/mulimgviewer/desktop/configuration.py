"""Viewer configuration files, control values, and session lifecycle."""
import json
import wx
from pathlib import Path

from ..src.config_values import STATIC_MENU_HOTKEYS, hotkey_parts, normalize_hotkeys, shortcut_editor_scope, shortcut_help
from ..src.config_values import CONTROL_NAMES, EDIT_MENU_ACTIONS, format_hotkey_for_menu, write_config
from . import localization
from ..src.config_values import CONFIGURATION_DRAFT_DELAY_MS, configuration_export_path, synchronize
from ..src.utils import get_resource_path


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


def settings_controls(owner):
    """Persist setting-panel values, excluding runtime navigation and file entry."""
    result = {}
    seen = set()
    for name, control in vars(owner).items():
        if name.startswith('_') or name == 'addfunc':
            continue
        if not isinstance(control, (wx.TextCtrl, wx.CheckBox, wx.Choice, wx.ColourPickerCtrl,
                                    wx.SpinCtrl, wx.SpinCtrlDouble, wx.Slider)) or id(control) in seen:
            continue
        parent = control.GetParent()
        while parent is not None and parent is not owner.scrolledWindow_set:
            parent = parent.GetParent()
        # Input mode lives in the toolbar but is still a persisted preference.
        if parent is None and name != 'choice_input_mode':
            continue
        seen.add(id(control))
        result[CONTROL_NAMES.get(name, name)] = control
    return result


def control_value(name, control):
    if isinstance(control, wx.Choice):
        return control.GetSelection() + (1 if name == 'power_mode' else 0)
    if isinstance(control, wx.ColourPickerCtrl):
        return list(control.GetColour().Get(includeAlpha=True))
    return control.GetValue()


def apply_value(name, control, value):
    if isinstance(control, wx.Choice):
        if isinstance(value, int) and not isinstance(value, bool):
            selection = value - (1 if name == 'power_mode' else 0)
            if 0 <= selection < control.GetCount():
                control.SetSelection(selection)
    elif isinstance(control, wx.ColourPickerCtrl):
        if isinstance(value, list) and len(value) in (3, 4) and all(
                isinstance(v, int) and 0 <= v <= 255 for v in value):
            control.SetColour(wx.Colour(*value))
    elif isinstance(control, wx.Slider):
        if isinstance(value,int) and not isinstance(value,bool) and control.GetMin()<=value<=control.GetMax():
            control.SetValue(value)
    elif isinstance(control, wx.TextCtrl):
        if isinstance(value, (str, int, float)) and not isinstance(value, bool):
            control.ChangeValue(str(value))
    elif isinstance(control, wx.CheckBox):
        if isinstance(value, bool):
            control.SetValue(value)
    elif isinstance(value, (int, float)) and not isinstance(value, bool):
        control.SetValue(value)


WX_TEXT_EDITORS = (wx.TextCtrl, wx.SearchCtrl, wx.ComboBox, wx.SpinCtrl, wx.SpinCtrlDouble)
WX_KEY_EDITORS = (*WX_TEXT_EDITORS, wx.Choice, wx.Slider, wx.CheckBox, wx.ColourPickerCtrl)


class ConfigurationMixin:
    """GUI configuration lifecycle; never owns playback workers or caches."""

    def _save_window_state(self):
        try:
            if self.IsMaximized():
                x, y = self._normal_window_pos
                w, h = self._normal_window_size
                maximized = True
            else:
                pos = self.GetPosition()
                size = self.GetSize()
                x, y = pos[0], pos[1]
                w, h = size[0], size[1]
                maximized = False
            state = {"x": int(x), "y": int(y), "w": int(w), "h": int(h), "maximized": maximized}
            if self._session_profile is not None:
                self._session_profile.update_window_state(state)
                return
            if self.output_config_path.exists():
                with open(self.output_config_path, "r", encoding="utf-8") as file:
                    data = json.load(file)
            else:
                data = {}
            data["window_state"] = {**state, 'sidebar_width_dip': self._sidebar_preferred_dip}
            write_config(self.output_config_path, data)
        except Exception:
            pass


    def _restore_window_state(self):
        if not self.output_config_path.exists():
            return
        try:
            data = self._read_session_preferences()
            window_state = data.get("window_state")
            if not isinstance(window_state, dict):
                return
            x = int(window_state["x"])
            y = int(window_state["y"])
            w = int(window_state["w"])
            h = int(window_state["h"])
            maximized = bool(window_state.get("maximized", False))
            self.SetSize((w, h))
            self.SetPosition((x, y))
            self._normal_window_pos = (x, y)
            self._normal_window_size = (w, h)
            if maximized:
                wx.CallAfter(self.Maximize, True)
        except Exception:
            pass


    def get_default_hotkeys(self):
        return dict(self.session.default_hotkeys)

    def parse_hotkey(self, key_name):
        binding = hotkey_parts(key_name)
        if binding is None:
            return None
        names, key = binding
        flags = {'CTRL': wx.ACCEL_CTRL, 'ALT': wx.ACCEL_ALT, 'SHIFT': wx.ACCEL_SHIFT}
        modifiers = wx.ACCEL_NORMAL
        for name in names:
            modifiers |= flags[name]
        if len(key) == 1:
            return modifiers, ord(key)
        if key == 'ESC':
            return modifiers, wx.WXK_ESCAPE
        return modifiers, getattr(wx, f'WXK_{key}')

    def normalize_hotkeys(self, hotkeys):
        return normalize_hotkeys(hotkeys, self.get_default_hotkeys())

    def get_hotkey_menu_items(self):
        return {action: (getattr(self, name), label)
                for action, (name, label) in EDIT_MENU_ACTIONS.items()}

    def update_hotkey_menu_labels(self):
        for action, (menu_item, base_label) in self.get_hotkey_menu_items().items():
            hotkey_text = format_hotkey_for_menu(self.hotkeys[action])
            # Menu labels create native accelerators too. Clearing only the
            # frame's AcceleratorTable leaves these active on some platforms.
            reserved = self._editor_keeps_shortcut(self.hotkeys[action])
            base_label = localization.tr(base_label)
            label = base_label if reserved else f"{base_label}\t{hotkey_text}"
            if menu_item.GetItemLabel() != label:
                menu_item.SetItemLabel(label)
        for name, binding in STATIC_MENU_HOTKEYS.items():
            if shortcut_editor_scope(*hotkey_parts(binding)) is not None:
                menu_item = getattr(self, name)
                base = menu_item.GetItemLabel().split('\t')[0]
                label = base if self._editor_keeps_shortcut(binding) else f"{base}\t{format_hotkey_for_menu(binding)}"
                if menu_item.GetItemLabel() != label:
                    menu_item.SetItemLabel(label)

    def _update_shortcut_help(self):
        hints = shortcut_help(self.hotkeys, localization.tr)
        for identifier, control in (
            ('previous', self.left_arrow_button), ('next', self.right_arrow_button),
            ('apply', self.refresh_button), ('play', self.play),
        ):
            control.SetToolTip(hints[identifier])
        self.settings_apply_hint.SetLabel(hints['settingsApplyHint'])

    def _editor_keeps_shortcut(self, binding):
        parts = hotkey_parts(binding)
        scope = shortcut_editor_scope(*parts) if parts else None
        return bool((scope == 'editor' and getattr(self, '_editing_accelerators', False))
                    or (scope == 'text' and getattr(self, '_editing_text_accelerators', False)))

    def _sync_accelerator_focus(self):
        if getattr(self, '_is_closing', False):
            return
        self._set_accelerator_focus(wx.Window.FindFocus())

    def _set_accelerator_focus(self, focus):
        while isinstance(focus, wx.Window) and focus is not self:
            if isinstance(focus, WX_KEY_EDITORS):
                break
            focus = focus.GetParent()
        editing = isinstance(focus, WX_KEY_EDITORS) and self.IsDescendant(focus)
        text = editing and isinstance(focus, WX_TEXT_EDITORS)
        self._editing_accelerators = editing
        self._editing_text_accelerators = text
        table = self._text_acceltbl if text else self._editing_acceltbl if editing else self.acceltbl
        self.SetAcceleratorTable(table)
        self.update_hotkey_menu_labels()


    def apply_hotkeys(self, hotkeys):
        hotkeys = self.normalize_hotkeys(hotkeys)
        entries = []
        for action, (menu_item, _) in self.get_hotkey_menu_items().items():
            parsed = self.parse_hotkey(hotkeys[action])
            if parsed is None:
                continue
            modifiers, keycode = parsed
            entry = (modifiers, keycode, menu_item.GetId())
            entries.append((entry, shortcut_editor_scope(*hotkey_parts(hotkeys[action]))))
        self.hotkeys = hotkeys
        self.acceltbl = wx.AcceleratorTable([entry for entry, _ in entries])
        self._editing_acceltbl = wx.AcceleratorTable([entry for entry, scope in entries if scope != 'editor'])
        self._text_acceltbl = wx.AcceleratorTable([entry for entry, scope in entries if scope is None])
        self._sync_accelerator_focus()
        self._update_shortcut_help()


    def _configuration_files(self):
        if self._session_profile is None:
            self._configuration_directory = Path(get_resource_path('configs'))
            self.output_config_path = self._configuration_directory / 'session_config.json'
        return synchronize(self._configuration_directory, self._gui_config_defaults, self.get_default_hotkeys(),
                           section_defaults=self._gui_section_defaults,
                           initialize_session=self._session_profile is None)


    def _configuration_store(self):
        return self.session.configuration_store(self._configuration_directory, session_path=self.output_config_path,
                                                profile=self._session_profile)

    def _capture_configuration(self, *, role='session', hotkeys=None):
        self._configuration_files()
        presentation = dict(language=localization.current_language(), hotkeys=self.hotkeys if hotkeys is None else hotkeys,
                            settings_sections=self._capture_settings_sections())
        return self.session.capture_configuration(
            self._configuration_store(), self._settings_values(), presentation=presentation,
            role=role, sidebar_width=self._sidebar_preferred_dip,
            interval_edited=getattr(self, '_interval_user_edited', False))

    def _save_session_configuration(self, hotkeys=None):
        self._stop_configuration_draft_timer()
        current = self._capture_configuration(hotkeys=hotkeys)
        self.session.save_configuration_draft(self._configuration_store(), current)

    def _bind_configuration_edits(self):
        event_types = (
            (wx.TextCtrl, wx.EVT_TEXT), (wx.Choice, wx.EVT_CHOICE),
            (wx.CheckBox, wx.EVT_CHECKBOX), (wx.ColourPickerCtrl, wx.EVT_COLOURPICKER_CHANGED),
            (wx.Slider, wx.EVT_SLIDER), (wx.SpinCtrl, wx.EVT_SPINCTRL),
            (wx.SpinCtrlDouble, wx.EVT_SPINCTRLDOUBLE),
        )
        for control in self._config_controls.values():
            for control_type, event_type in event_types:
                if isinstance(control, control_type):
                    control.Bind(event_type, self._schedule_configuration_draft)
                    break
        self.Bind(wx.EVT_WINDOW_DESTROY, self._configuration_window_destroyed)

    def _schedule_configuration_draft(self, event=None):
        if event is not None:
            event.Skip()
        if self._is_closing:
            return
        timer = self._configuration_draft_timer
        if timer is None:
            self._configuration_draft_timer = wx.CallLater(
                CONFIGURATION_DRAFT_DELAY_MS, self._autosave_configuration_draft)
        else:
            timer.Start(CONFIGURATION_DRAFT_DELAY_MS)

    def _autosave_configuration_draft(self):
        self._configuration_draft_timer = None
        if not self._is_closing:
            try:
                with self.session.configuration_feedback():
                    self._save_session_configuration()
            except (OSError, ValueError, TypeError) as error:
                self._present_command_error(error)
            else:
                self.update_status_bar_for_current_page()

    def _stop_configuration_draft_timer(self):
        timer, self._configuration_draft_timer = self._configuration_draft_timer, None
        if timer is not None:
            timer.Stop()

    def _configuration_window_destroyed(self, event):
        if event.GetEventObject() is self:
            self._stop_configuration_draft_timer()
        event.Skip()


    def save_configuration(self, event):
        try:
            with self.session.configuration_feedback():
                current = self._capture_configuration(role='load')
                self.session.save_manual_configuration(self._configuration_store(), current)
        except (OSError, ValueError, TypeError) as error:
            self._present_command_error(error)
        else:
            self.update_status_bar_for_current_page()


    def load_configuration(self, event, config_name="userdef_config.json"):
        role = {'userdef_config.json': 'load', 'default_config.json': 'reset',
                'session_config.json': 'session'}.get(config_name)
        try:
            with self.session.configuration_feedback():
                self._configuration_files()
                config, playback = self.session.restore_configuration(
                    self._configuration_store(), role or 'file', path=self._configuration_directory / config_name,
                    defaults=self._gui_config_defaults)
        except (OSError, ValueError, TypeError) as error:
            self._present_command_error(error)
            return
        self._present_configuration(config, playback)

    def _present_configuration(self, full_config, playback):
        self._stop_configuration_draft_timer()
        for name, control in self._config_controls.items():
            # Reset first so invalid values cannot inherit a previous session's UI.
            apply_value(name, control, self._gui_config_defaults[name])
            apply_value(name, control, full_config['output'].get(name))
        localization.set_language(full_config.get('language'))
        self._restore_settings_sections(full_config.get('settings_sections'))
        self._sync_title_controls()
        self._sync_save_controls()
        self._set_output_directory(self.output_directory.GetValue())
        self._present_playback_settings(playback, show_applied_skip=False)
        self._restore_sidebar_width(full_config.get('window_state', {}))
        self.apply_hotkeys(full_config.get('hotkeys', {}))
        self.update_status_bar_for_current_page()


    def reset_configuration(self, event):
        self.load_configuration(event, config_name="default_config.json")

    def import_configuration(self, event):
        title = localization.tr('Import configuration file')
        locations = self.session.picker_locations
        with wx.FileDialog(self, title, defaultDir=locations.initial('configuration-import'),
                           wildcard='JSON (*.json)|*.json', style=wx.FD_OPEN | wx.FD_FILE_MUST_EXIST) as dialog:
            while dialog.ShowModal() == wx.ID_OK:
                path = dialog.GetPath()
                locations.remember('configuration-import', path)
                try:
                    with self.session.configuration_feedback():
                        config, playback = self.session.restore_configuration(
                            self._configuration_store(), 'import', path=path,
                            defaults=self._gui_config_defaults)
                except (OSError, ValueError, TypeError) as error:
                    self._present_command_error(error)
                    wx.MessageBox(localization.tr(str(error)), title, wx.OK | wx.ICON_ERROR, self)
                else:
                    self._present_configuration(config, playback)
                    return

    def export_configuration(self, event):
        title = localization.tr('Export configuration file')
        locations = self.session.picker_locations
        directory = locations.initial('configuration-export', preferred=self.out_path_str)
        with wx.FileDialog(self, title, defaultDir=directory, defaultFile='mulimgviewer-settings.json',
                           wildcard='JSON (*.json)|*.json', style=wx.FD_SAVE) as dialog:
            while dialog.ShowModal() == wx.ID_OK:
                chosen = Path(dialog.GetPath())
                locations.remember('configuration-export', chosen)
                try:
                    with self.session.configuration_feedback():
                        path = str(configuration_export_path(chosen.parent, chosen.name))
                        store = self._configuration_store()
                        document = self._capture_configuration()
                        try:
                            self.session.export_configuration_file(store, path, document, overwrite=False)
                        except FileExistsError:
                            if not confirm_file_replacement(self, path):
                                continue
                            self.session.export_configuration_file(store, path, document, overwrite=True)
                except (OSError, ValueError, TypeError) as error:
                    self._present_command_error(error)
                    wx.MessageBox(localization.tr(str(error)), title, wx.OK | wx.ICON_ERROR, self)
                else:
                    self.update_status_bar_for_current_page()
                    return

    def show_preferences(self, event):
        tr = localization.tr
        with wx.Dialog(self, title=tr('Shortcuts / EXIF'), style=wx.DEFAULT_DIALOG_STYLE | wx.RESIZE_BORDER) as dialog:
            layout = wx.BoxSizer(wx.VERTICAL)
            tabs = wx.Notebook(dialog)
            controls = {}
            for key, title, values in (('hotkeys', 'Shortcuts', self.hotkeys),
                                       ('exif_display', 'EXIF', self.session.exif_configuration()['exif_display'])):
                page = wx.ScrolledWindow(tabs)
                page.SetScrollRate(0, self.FromDIP(12))
                shortcuts = key == 'hotkeys'
                rows = wx.FlexGridSizer(cols=2 if shortcuts else 1, vgap=self.FromDIP(4), hgap=self.FromDIP(10))
                rows.AddGrowableCol(1 if shortcuts else 0)
                controls[key] = fields = {}
                for name, value in values.items():
                    if shortcuts:
                        label = tr(EDIT_MENU_ACTIONS[name][1])
                        rows.Add(wx.StaticText(page, label=label), 0, wx.ALIGN_CENTER_VERTICAL)
                        fields[name] = wx.TextCtrl(page, value=value)
                    else:
                        fields[name] = wx.CheckBox(page, label=tr(name))
                        fields[name].SetValue(value)
                    rows.Add(fields[name], 0, wx.EXPAND)
                page.SetSizer(rows)
                tabs.AddPage(page, tr(title))
            layout.Add(tabs, 1, wx.EXPAND | wx.ALL, self.FromDIP(8))
            buttons = dialog.CreateSeparatedButtonSizer(wx.OK | wx.CANCEL)
            dialog.FindWindow(wx.ID_OK).SetLabel(tr('Apply'))
            dialog.FindWindow(wx.ID_CANCEL).SetLabel(tr('Close'))
            layout.Add(buttons, 0, wx.EXPAND | wx.ALL, self.FromDIP(8))
            dialog.SetSizer(layout)
            dialog.SetClientSize(self.FromDIP(wx.Size(420, 420)))
            dialog.CentreOnParent()
            while dialog.ShowModal() == wx.ID_OK:
                changes = {section: {name: widget.GetValue() for name, widget in fields.items()}
                           for section, fields in controls.items()}
                try:
                    bindings = self.session.update_preferences(
                        changes, self.hotkeys, self.get_default_hotkeys(), persist=self._save_session_configuration)
                except (OSError, TypeError, ValueError) as error:
                    self._present_command_error(error)
                    wx.MessageBox(tr(str(error)), tr('Shortcuts / EXIF'), wx.OK | wx.ICON_ERROR, dialog)
                    continue
                self.apply_hotkeys(bindings)
                self.update_status_bar_for_current_page()
                break


    def _initialize_configuration_paths(self, profile):
        self._configuration_draft_timer = None
        self._configuration_directory = Path(get_resource_path('configs'))
        self._session_profile = profile
        self.output_config_path = profile.path if profile is not None else self._configuration_directory / 'session_config.json'

    def _initialize_hotkeys(self):
        self.hotkeys = self.get_default_hotkeys()
        try:
            self.hotkeys = self.normalize_hotkeys(self._read_session_preferences().get("hotkeys", {}))
        except (OSError, ValueError, TypeError, AttributeError):
            pass
        self.apply_hotkeys(self.hotkeys)

    def _read_session_preferences(self):
        if self._session_profile is not None:
            return self._session_profile.read()
        return json.loads(self.output_config_path.read_text(encoding='utf-8'))

    def _capture_configuration_defaults(self):
        # Capture pristine GUI values before loading the saved session.
        self._gui_section_defaults = self._capture_settings_sections()
        self._config_controls = settings_controls(self)
        self._gui_config_defaults = {name: control_value(name, control)
                                     for name, control in self._config_controls.items()}
