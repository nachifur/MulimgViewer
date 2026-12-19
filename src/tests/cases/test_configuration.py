"""Real GUI configuration startup, migration, save/load and reset regressions."""
import json
import os
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch, Mock

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'src'))
import wx
from mulimgviewer.desktop.ui.main import MulimgViewer
from mulimgviewer.src.config_values import synchronize, write_config, migrate_config_roles
from mulimgviewer.src.utils import get_resource_path


class ConfigurationViewer(MulimgViewer):
    def check_version(self):
        pass

    def _restore_window_state(self):
        pass


class ConfigurationTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = wx.App.Get() or wx.App(False)

    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.previous = os.getcwd()
        os.chdir(self.temp.name)
        self.directory = Path(self.temp.name) / 'configs'
        self.frames = []
        def resources(name):
            return str(self.directory) if str(name) == 'configs' else get_resource_path(name)
        self.patch = patch('mulimgviewer.desktop.ui.main.get_resource_path', side_effect=resources)
        self.patch.start()
        self.config_patch = patch('mulimgviewer.desktop.ui.configuration.get_resource_path', side_effect=resources)
        self.config_patch.start()

    def test_old_save_shortcuts_migrate_to_single_escape_pause_action(self):
        from mulimgviewer.src.config_values import read_config
        self.directory.mkdir()
        path=self.directory/'legacy_hotkeys.json'
        write_config(path,{'output':{},'hotkeys':{'pause_save':'F8','cancel_save':'ESC','save_img':'CTRL+S'}})
        value=read_config(path)['hotkeys']
        self.assertNotIn('pause_save',value);self.assertNotIn('cancel_save',value)
        self.assertEqual(value['pause_tasks'],'ESC')
        self.assertEqual(value['save_img'],'CTRL+S')
        frame=self.frame();frame.apply_hotkeys({'pause_save':'F8','cancel_save':'ESC'})
        self.assertEqual(frame.hotkeys['pause_tasks'],'ESC')
        self.assertNotIn('F8',frame.hotkeys.values())

    def test_failed_language_save_preserves_the_current_language_in_both_clients(self):
        from mulimgviewer.browser.browser_controls import BrowserSession
        from mulimgviewer.desktop.ui import localization
        from mulimgviewer.src.config_values import ConfigurationStore

        frame = self.frame()
        previous = localization.current_language()
        self.addCleanup(localization.set_language, previous)
        browser = BrowserSession(self.directory.parent / 'web-session.json', configuration_directory=self.directory)
        self.addCleanup(browser.close)
        code = 'fr' if previous != 'fr' and browser.language != 'fr' else 'de'
        web_previous = browser.language
        menu = frame._language_items[code]
        with patch.object(ConfigurationStore, 'save', side_effect=PermissionError('Cannot save language')):
            handled = frame.ProcessWindowEvent(wx.CommandEvent(wx.EVT_MENU.typeId, menu.GetId()))
            self.assertTrue(handled)
            with self.assertRaisesRegex(PermissionError, 'Cannot save language'):
                browser.translations(code)
        self.assertEqual(localization.current_language(), previous)
        self.assertTrue(frame._language_items[previous].IsChecked())
        self.assertEqual(browser.language, web_previous)
        self.assertEqual(frame.main_status_bar.GetStatusText(2), 'Cannot save language')
        self.assertEqual(browser.status_fields()[2][0], 'Cannot save language')

    def test_failed_configuration_restore_keeps_the_live_settings_in_both_clients(self):
        from mulimgviewer.browser.browser_controls import BrowserSession
        from mulimgviewer.src.config_values import ConfigurationStore

        frame = self.frame()
        frame.row_col.ChangeValue('3,4')
        frame._save_session_configuration()
        browser = BrowserSession(self.directory.parent / 'web-session.json', configuration_directory=self.directory)
        self.addCleanup(browser.close)
        browser.configuration({'action': 'draft', 'output': {'row_col': '3,4'}})
        write_config(self.directory / 'userdef_config.json', {
            'output': {'row_col': '1,1', 'video_mode': not frame.session.input_video_mode},
        })
        modes = {session: session.input_video_mode for session in (frame.session, browser)}
        with patch.object(ConfigurationStore, 'save', side_effect=PermissionError('Cannot write test settings')):
            frame.load_configuration(None)
            with self.assertRaisesRegex(PermissionError, 'Cannot write'):
                browser.configuration({'action': 'load'})
        self.assertEqual(frame.row_col.GetValue(), '3,4')
        for session, original in modes.items():
            self.assertEqual(session.configuration_values()['row_col'], '3,4')
            self.assertEqual(session.input_video_mode, original)
        self.assertEqual(frame.main_status_bar.GetStatusText(2), 'Cannot write test settings')
        self.assertEqual(browser.status_fields()[2][0], 'Cannot write test settings')
        frame.load_configuration(None)
        browser.configuration({'action': 'load'})
        self.assertEqual(frame.row_col.GetValue(), '1,1')
        self.assertEqual(browser.configuration_values()['row_col'], '1,1')

    def test_static_menu_shortcuts_are_reserved_in_both_clients(self):
        from mulimgviewer.browser.browser_controls import BrowserSession
        from mulimgviewer.src.config_values import STATIC_MENU_HOTKEYS, hotkey_parts

        frame = self.frame()
        browser = BrowserSession()
        self.addCleanup(browser.close)
        for name, expected in STATIC_MENU_HOTKEYS.items():
            menu_accelerator = getattr(frame, name).GetAccel()
            modifiers, key = frame.parse_hotkey(expected)
            self.assertEqual((menu_accelerator.GetFlags(), menu_accelerator.GetKeyCode()), (modifiers, key))
            web = browser.form_layout()['menu_shortcuts'][name]
            self.assertEqual((web['modifiers'], web['key']), hotkey_parts(expected))
        for key in ('F1', 'F2', 'CONTROL+E'):
            requested = {'pause_tasks': key, 'next_img': 'CTRL+J'}
            # File imports still salvage the other bindings from older configurations.
            frame.apply_hotkeys(requested)
            document = {'output': {}, 'hotkeys': requested}
            result = browser.configuration({'action': 'import', 'document': document})['hotkeys']
            self.assertEqual(frame.hotkeys, result)
            self.assertEqual(result['pause_tasks'], frame.get_default_hotkeys()['pause_tasks'])
            self.assertEqual(result['next_img'], 'CTRL+J')

    def test_invalid_shortcut_edits_preserve_saved_bindings_and_exif_in_both_clients(self):
        from mulimgviewer.browser.browser_controls import BrowserSession
        from mulimgviewer.src.config_values import INVALID_SHORTCUT

        frame = self.frame()
        path = self.directory.parent / 'web-session.json'
        browser = BrowserSession(path, configuration_directory=self.directory)
        self.addCleanup(browser.close)
        bindings = dict(frame.hotkeys, next_img='CTRL+J', pause_tasks='F7')
        frame.apply_hotkeys(bindings)
        frame._save_session_configuration()
        browser.preferences({'hotkeys': bindings})
        files = (frame.output_config_path, path)
        before = [file.read_bytes() for file in files]
        field = next(iter(frame.session.exif))
        original = dict(frame.session.exif)
        self.assertEqual(original, browser.exif)
        for key in ('', '  ', 'Ctrl++Q', 'F25', 'Ctrl+Control+T', 'Control+J', 'ArrowLeft', 'Control+E', 'F1'):
            with self.subTest(key=key):
                changes = dict(hotkeys={'pause_tasks': key, 'save_img': 'F6'},
                               exif_display={field: not original[field]})
                with self.assertRaises(ValueError) as native_error:
                    frame.session.update_preferences(changes, frame.hotkeys, frame.get_default_hotkeys(),
                                                     persist=frame._save_session_configuration)
                with self.assertRaises(ValueError) as web_error:
                    browser.preferences(changes)
                for error in (native_error, web_error):
                    self.assertEqual(str(error.exception), INVALID_SHORTCUT)
                self.assertEqual(frame.hotkeys, bindings)
                self.assertEqual(browser.hotkeys, bindings)
                self.assertEqual(frame.session.exif, original)
                self.assertEqual(browser.exif, original)
                self.assertEqual([file.read_bytes() for file in files], before)

    def test_native_shortcut_editor_keeps_invalid_edits_for_correction(self):
        from mulimgviewer.desktop.ui.localization import tr
        from mulimgviewer.src.config_values import INVALID_SHORTCUT

        frame = self.frame()
        initial = dict(frame.hotkeys)
        attempts = []

        def edit(dialog):
            notebook = next((child for child in dialog.GetChildren() if isinstance(child, wx.Notebook)), None)
            self.assertIsNotNone(notebook)
            fields = {child.GetValue(): child for child in notebook.GetPage(0).GetChildren()
                      if isinstance(child, wx.TextCtrl)}
            if not attempts:
                fields[initial['next_img']].ChangeValue('Control+S')
                fields[initial['last_img']].ChangeValue('F6')
            else:
                self.assertEqual(frame.hotkeys, initial)
                self.assertIn('Control+S', fields)
                self.assertIn('F6', fields)
                fields['Control+S'].ChangeValue('F7')
            attempts.append(dialog)
            self.assertLessEqual(len(attempts), 2)
            return wx.ID_OK

        with patch.object(wx.Dialog, 'ShowModal', edit), patch.object(wx, 'MessageBox') as message:
            frame.show_preferences(None)
        self.assertEqual(len(attempts), 2)
        self.assertIs(attempts[0], attempts[1])
        message.assert_called_once()
        self.assertEqual(message.call_args.args[0], tr(INVALID_SHORTCUT))
        self.assertEqual(frame.hotkeys, dict(initial, next_img='F7', last_img='F6'))
        self.assertEqual(self.read('session_config.json')['hotkeys'], frame.hotkeys)

    def test_conflicting_view_controls_restore_the_same_in_both_clients(self):
        from mulimgviewer.browser.browser_controls import BrowserSession

        frame = self.frame()
        fields = ('parallel_to_sequential', 'parallel_sequential', 'show_all_func', 'show_custom_func')
        write_config(self.directory / 'userdef_config.json', {'output': dict.fromkeys(fields, True)})
        frame.load_configuration(None)
        browser = BrowserSession(self.directory.parent / 'web-session.json', configuration_directory=self.directory)
        self.addCleanup(browser.close)
        values = browser.configuration({'action': 'load'})['output']
        for field, desired in zip(fields, (True, False, True, False)):
            self.assertEqual(getattr(frame, field).GetValue(), desired)
            self.assertEqual(values[field], desired)
        browser.options['parallel_to_sequential'] = True
        self.assertFalse(browser.configure({'parallel_sequential': True})['parallel_to_sequential'])

    def test_desktop_and_browser_share_manual_configuration(self):
        from mulimgviewer.browser.browser_controls import BrowserSession

        frame = self.frame()
        frame.row_col.ChangeValue('2,3')
        frame.save_configuration(None)
        manual = self.read()
        manual['window_state']['sidebar_width_dip'] = 325
        write_config(self.directory / 'userdef_config.json', manual)
        web_path = self.directory.parent / 'web-session.json'
        browser = BrowserSession(web_path, configuration_directory=self.directory)
        self.addCleanup(browser.close)
        self.assertEqual(browser.configuration({'action': 'load'})['output']['row_col'], '2,3')
        fields = {field['name']: field['value'] for field in browser.fields()}
        self.assertEqual(fields['row_col'], '2,3')

        from mulimgviewer.src.config_values import EDIT_MENU_ACTIONS
        desktop_actions = frame.get_hotkey_menu_items()
        browser_actions = browser.preferences({})['edit_menu']
        self.assertEqual(set(desktop_actions), {entry['action'] for entry in browser_actions.values()})
        self.assertEqual(set(browser_actions), {name for name, _ in EDIT_MENU_ACTIONS.values()})
        for name, details in browser_actions.items():
            item, label = desktop_actions[details['action']]
            self.assertIs(item, getattr(frame, name))
            self.assertEqual(label, details['label'])

        browser.configuration({'action': 'save', 'output': {'row_col': '3,2', 'interval': '0.43'},
                               'settings_sections': browser.sections})
        frame.load_configuration(None)
        self.assertEqual(frame.row_col.GetValue(), '3,2')
        self.assertEqual(float(frame.interval.GetValue()), 0.43)

        browser_reset = browser.configuration({'action': 'reset'})
        frame.reset_configuration(None)
        self.assertEqual(frame.row_col.GetValue(), browser_reset['output']['row_col'])
        self.assertEqual(self.read()['output']['row_col'], '3,2')
        self.assertEqual(self.read()['window_state']['sidebar_width_dip'], 325)
        self.assertEqual(json.loads(web_path.read_text(encoding='utf-8'))['output']['row_col'],
                         browser_reset['output']['row_col'])

    def test_recent_configuration_is_shared_and_merges_edits_from_both_windows(self):
        from mulimgviewer.browser.browser_controls import BrowserSession
        from mulimgviewer.src.config_values import SessionProfile

        user_path = self.directory.parent / 'profile'
        old_native = self.directory / 'session_config.json'
        old_browser = user_path / 'web-session.json'
        write_config(old_native, {'output': {'row_col': '2,3'}})
        write_config(old_browser, {'output': {'row_col': '3,4'}})
        os.utime(old_native, (1000000000, 1000000000))
        os.utime(old_browser, (1000000010, 1000000010))
        originals = old_native.read_bytes(), old_browser.read_bytes()
        native = self.frame(session_profile=SessionProfile.for_application(self.directory, user_directory=user_path))
        self.assertEqual(native.row_col.GetValue(), '3,4')
        browser = BrowserSession(configuration_directory=self.directory, session_profile=SessionProfile.for_application(
            self.directory, user_directory=user_path))
        self.addCleanup(browser.close)
        self.assertEqual(browser.options['row_col'], '3,4')
        browser.configuration({'action': 'draft', 'output': {'row_col': '3,5'}})
        browser.configuration({'action': 'sidebar-width', 'width': 360})
        native.interval.ChangeValue('.43')
        native._interval_user_edited = True
        native._save_session_configuration()
        native._save_window_state()
        # The still-open browser must retain the interval most recently saved by wx.
        browser.configuration({'action': 'draft', 'output': {'row_col': '3,6'}})
        saved = json.loads((user_path / 'session_config.json').read_text(encoding='utf-8'))
        self.assertEqual((saved['output']['row_col'], saved['output']['interval']), ('3,6', '0.43'))
        self.assertEqual(saved['window_state']['sidebar_width_dip'], 360)
        self.assertIn('x', saved['window_state'])
        self.assertEqual(originals, (old_native.read_bytes(), old_browser.read_bytes()))

        restarted = self.frame(session_profile=SessionProfile.for_application(self.directory, user_directory=user_path))
        self.assertEqual(restarted.row_col.GetValue(), '3,6')
        self.assertEqual(float(restarted.interval.GetValue()), .43)
        self.assertEqual(restarted._sidebar_preferred_dip, 360)

    def test_out_of_range_profile_values_restore_the_same_controls(self):
        from mulimgviewer.browser.browser_controls import BrowserSession

        frame = self.frame()
        browser = BrowserSession(configuration_directory=self.directory)
        self.addCleanup(browser.close)
        document = frame._configuration_store().load('reset')
        invalid = {'title_position': 99, 'image_interp': -1, 'save_quality': 255, 'foreground_slider': -1,
                   'choice_output': 99, 'title_font': 999, 'customfunc_choice': 999, 'cache_frames': '0.5'}
        document['output'].update(invalid)
        document.pop('title_font_name', None)
        write_config(self.directory / 'userdef_config.json', document)
        frame.load_configuration(None)
        web = browser.configuration({'action': 'load'})['output']
        native = frame._settings_values()
        for name in invalid:
            with self.subTest(setting=name):
                self.assertEqual(native[name], browser.defaults[name])
                self.assertEqual(web[name], native[name])

    def test_browser_reopens_unapplied_draft_and_preserves_manual_configuration(self):
        from mulimgviewer.browser.browser_controls import BrowserSession

        frame = self.frame()
        frame.row_col.ChangeValue('2,2')
        frame.save_configuration(None)
        manual = self.read()
        web_path = self.directory.parent / 'web-session.json'
        browser = BrowserSession(web_path, configuration_directory=self.directory)
        self.addCleanup(browser.close)
        self.assertEqual(browser.options['row_col'], '2,2')
        browser.configuration({'action': 'draft', 'output': {'row_col': '2,3', 'choice_input_mode': 3}})
        self.assertEqual(browser.options['row_col'], '2,2')
        self.assertEqual(self.read(), manual)
        reopened = BrowserSession(web_path, configuration_directory=self.directory)
        self.addCleanup(reopened.close)
        self.assertEqual(reopened.options['row_col'], '2,3')
        self.assertEqual(reopened.options['choice_input_mode'], 3)

    def test_capture_validates_cache_draft_without_changing_live_settings(self):
        from mulimgviewer.browser.browser_controls import BrowserSession

        frame = self.frame()
        browser = BrowserSession(configuration_directory=self.directory)
        self.addCleanup(browser.close)
        frame.cache_frames.ChangeValue('not an integer')
        frame.cache_multiplier.ChangeValue('5')
        frame.row_col13.ChangeValue('7')
        before = (frame.session.cfg.cache_multiplier, frame.session.cfg.skip_frames)
        desktop_values = frame._capture_configuration()['output']
        web_values = browser.configuration({'action': 'export', 'output': frame._settings_values(),
                                           'settings_sections': browser.sections})['output']
        for key in ('cache_frames', 'cache_multiplier', 'skip_frames', 'interval'):
            self.assertEqual(desktop_values[key], web_values[key])
        self.assertEqual(desktop_values['cache_frames'], '2')
        self.assertEqual(desktop_values['cache_multiplier'], '5')
        self.assertEqual(desktop_values['skip_frames'], '7')
        self.assertEqual((frame.session.cfg.cache_multiplier, frame.session.cfg.skip_frames), before)

    def test_import_picker_retries_a_failed_selection_without_reopening_from_main_window(self):
        frame = self.frame()
        invalid = self.directory.parent / 'invalid.json'
        invalid.write_text('{bad', encoding='utf-8')
        valid = self.directory.parent / 'ok.json'
        write_config(valid, {'output': {'row_col': '3,4'}})
        with patch('wx.FileDialog') as dialog_type, patch('wx.MessageBox') as message:
            dialog = dialog_type.return_value.__enter__.return_value
            dialog.ShowModal.return_value = wx.ID_OK
            dialog.GetPath.side_effect = [str(invalid), str(valid)]
            frame.import_configuration(None)
        self.assertEqual(dialog.ShowModal.call_count, 2)
        message.assert_called_once()
        self.assertEqual(frame.row_col.GetValue(), '3,4')

    def test_native_confirmation_uses_application_labels_and_cancel_by_default(self):
        from mulimgviewer.desktop.ui.dialogs.dialogs import confirm_viewer_action
        from mulimgviewer.src.localization import set_language, tr

        frame = self.frame()
        set_language('zh_CN')
        self.addCleanup(set_language, 'en')
        for title, action in (('Export', 'Export'), ('Confirm Removal', 'Remove')):
            def inspect(dialog):
                confirm = dialog.FindWindow(wx.ID_OK)
                cancel = dialog.FindWindow(wx.ID_CANCEL)
                self.assertEqual(confirm.GetLabel(), tr(action))
                self.assertEqual(cancel.GetLabel(), tr('Cancel'))
                self.assertEqual(dialog.GetTitle(), tr(title))
                self.assertEqual(dialog.GetDefaultItem(), cancel)
                self.assertEqual(dialog.GetEscapeId(), wx.ID_CANCEL)
                return wx.ID_CANCEL

            with self.subTest(action=action), patch.object(wx.Dialog, 'ShowModal', new=inspect):
                self.assertFalse(confirm_viewer_action(frame, title, 'question', action))

    def test_configuration_export_requires_the_same_existing_output_folder(self):
        from mulimgviewer.browser.browser_controls import BrowserSession

        frame = self.frame()
        browser = BrowserSession()
        self.addCleanup(browser.close)
        missing = self.directory.parent / 'removed'
        target = missing / 'preferences.json'
        frame._set_output_directory(str(self.directory.parent))
        export = dict(action='export-file', directory=str(missing), name=target.name,
                      output=frame._settings_values(), settings_sections=browser.sections)
        with patch('wx.FileDialog') as dialog_type, patch('wx.MessageBox') as message:
            dialog = dialog_type.return_value.__enter__.return_value
            dialog.ShowModal.side_effect = [wx.ID_OK, wx.ID_CANCEL]
            dialog.GetPath.return_value = str(target)
            frame.export_configuration(None)
        self.assertEqual(dialog_type.call_args.kwargs['defaultDir'], str(self.directory.parent))
        with self.assertRaisesRegex(ValueError, 'Choose output dir'):
            browser.configuration(export)
        self.assertTrue(frame.session.has_status_error('Choose output dir'))
        self.assertTrue(browser.has_status_error('Choose output dir'))
        message.assert_called_once()
        self.assertFalse(missing.exists())

    def test_configuration_export_rejects_non_json_paths_in_both_clients(self):
        from mulimgviewer.browser.browser_controls import BrowserSession

        frame = self.frame()
        browser = BrowserSession()
        self.addCleanup(browser.close)
        path = self.directory.parent / 'preferences.txt'
        with patch('wx.FileDialog') as dialog_type, patch('wx.MessageBox') as message:
            dialog = dialog_type.return_value.__enter__.return_value
            dialog.ShowModal.side_effect = [wx.ID_OK, wx.ID_CANCEL]
            dialog.GetPath.return_value = str(path)
            frame.export_configuration(None)
        with self.assertRaisesRegex(ValueError, 'JSON'):
            browser.configuration(dict(action='export-file', directory=str(path.parent), name=path.name,
                                       output=frame._settings_values(), settings_sections=browser.sections))
        self.assertTrue(frame.session.has_status_error('JSON (*.json)'))
        message.assert_called_once()
        self.assertFalse(path.exists())

    def test_export_picker_only_replaces_a_file_after_confirmation(self):
        frame = self.frame()
        existing = self.directory.parent / 'existing.json'
        existing.write_bytes(b'keep original')
        other = self.directory.parent / 'other.json'
        with patch('wx.FileDialog') as dialog_type, \
                patch('mulimgviewer.desktop.ui.configuration.confirm_file_replacement', return_value=False) as confirm:
            dialog = dialog_type.return_value.__enter__.return_value
            dialog.ShowModal.return_value = wx.ID_OK
            dialog.GetPath.side_effect = [str(existing.with_suffix('')), str(other.with_suffix(''))]
            frame.export_configuration(None)
        confirm.assert_called_once_with(frame, str(existing))
        self.assertEqual(existing.read_bytes(), b'keep original')
        self.assertTrue(other.is_file())

    def test_exif_import_is_staged_and_exports_the_same_configuration(self):
        import piexif
        from PIL import Image
        from mulimgviewer.browser.browser_controls import BrowserSession

        folder = self.directory.parent / 'input'
        folder.mkdir()
        source = folder / 'metadata.jpg'
        Image.new('RGB', (80, 60), 'white').save(source, exif=piexif.dump({
            '0th': {piexif.ImageIFD.ImageDescription: b'Fixture camera'},
        }))
        frame = self.frame()
        browser = BrowserSession(configuration_directory=self.directory)
        self.addCleanup(browser.close)
        frame.title_exif.SetValue(True)
        self.assertTrue(frame._open_input([str(folder)], 0, video=False))
        browser.handle({'action': 'open', 'paths': [str(folder)], 'settings': frame.session.options})

        configuration = frame._configuration_store().load('reset')
        configuration['output'].update(frame.session.options)
        configuration['exif_display']['ImageDescription'] = False
        configuration['exif_tag_mappings']['0th'][str(piexif.ImageIFD.ImageDescription)] = 'Make'
        portable = folder.parent / 'import.json'
        write_config(portable, configuration)
        before = frame.session.manager.exif_cache_key

        with patch('wx.FileDialog') as dialog_type:
            dialog = dialog_type.return_value.__enter__.return_value
            dialog.ShowModal.return_value = wx.ID_OK
            dialog.GetPath.return_value = str(portable)
            event = wx.CommandEvent(wx.EVT_BUTTON.typeId, frame.import_config_button.GetId())
            frame.import_config_button.ProcessWindowEvent(event)

        browser.configuration({'action': 'import-file', 'path': str(portable)})
        self.assertEqual(frame.session.manager.exif_cache_key, before)
        self.assertEqual(browser.manager.exif_cache_key, before)
        frame.refresh(None)
        browser.handle({'action': 'refresh', 'settings': {}})
        self.assertNotEqual(frame.session.manager.exif_cache_key, before)
        for session in (frame.session, browser):
            exif = session.manager.extract_complete_exif(source)['formatted_exif']
            self.assertEqual(exif['Make'], 'Fixture camera')

        web_target = folder.parent / 'web-export.json'
        web_target.write_bytes(b'keep')
        export = {'action': 'export-file', 'directory': str(web_target.parent), 'name': web_target.name,
                  'output': {}, 'settings_sections': browser.sections}
        self.assertTrue(browser.configuration(export)['exists'])
        self.assertEqual(web_target.read_bytes(), b'keep')
        self.assertFalse(browser.configuration({**export, 'overwrite': True})['exists'])
        self.assertEqual(browser.status_fields()[2][0], f'Exported: {web_target}')
        browser_export = json.loads(web_target.read_text(encoding='utf-8'))
        target = folder.parent / 'export.json'
        with patch('wx.FileDialog') as dialog_type:
            dialog = dialog_type.return_value.__enter__.return_value
            dialog.ShowModal.return_value = wx.ID_OK
            dialog.GetPath.return_value = str(target)
            event = wx.CommandEvent(wx.EVT_BUTTON.typeId, frame.export_config_button.GetId())
            frame.export_config_button.ProcessWindowEvent(event)
        native_export = json.loads(target.read_text(encoding='utf-8'))
        self.assertEqual(frame.main_status_bar.GetStatusText(2), f'Exported: {target}')
        for field in ('exif_display', 'exif_tag_mappings'):
            self.assertEqual(browser_export[field], native_export[field])

    def test_output_folder_picker_starts_from_a_valid_configured_directory(self):
        frame = self.frame()
        target = Path(self.temp.name) / 'videos and images'
        target.mkdir()
        dialog = Mock()
        dialog.ShowModal.return_value = wx.ID_CANCEL
        for value, expected in ((str(target), str(target)), (str(target / 'removed'), str(Path.home()))):
            frame._set_output_directory(value)
            with patch.object(wx, 'DirDialog', return_value=dialog) as picker:
                self.assertIsNone(frame._choose_output_directory())
            self.assertEqual(picker.call_args.args[2], expected)

    def test_current_session_settings_initialize_both_clients_before_opening_a_source(self):
        from mulimgviewer.browser.browser_controls import BrowserSession

        write_config(self.directory / 'config_schema.json', {'roles_version': 2})
        path = self.directory / 'session_config.json'
        saved = dict(row_col='3,2', show_scale='0.5,0.5', save_format=1, follow_system_scale=True)
        write_config(path, {'output': saved})
        native = self.frame()
        web = BrowserSession(path, configuration_directory=self.directory)
        self.addCleanup(web.close)
        for session in (native.session, web):
            options = session.configure({})
            self.assertEqual({name: options[name] for name in saved}, saved)

    def test_exif_options_use_native_checkbox_labels_and_save(self):
        from mulimgviewer.desktop.ui.localization import tr

        frame = self.frame()
        original = frame.session.exif_configuration()['exif_display']
        name = next(iter(original))

        def select_exif(dialog):
            notebook = next((child for child in dialog.GetChildren() if isinstance(child, wx.Notebook)), None)
            self.assertIsNotNone(notebook)
            page = notebook.GetPage(1)
            checkboxes = {child.GetLabel(): child for child in page.GetChildren() if isinstance(child, wx.CheckBox)}
            self.assertEqual(set(checkboxes), {tr(field) for field in original})
            checkbox = checkboxes[tr(name)]
            self.assertEqual(checkbox.GetValue(), original[name])
            checkbox.SetValue(not original[name])
            return wx.ID_OK

        with patch.object(wx.Dialog, 'ShowModal', select_exif):
            frame.show_preferences(None)

        self.assertEqual(frame.session.exif_configuration()['exif_display'],
                         {**original, name: not original[name]})

    def test_preference_save_failure_rolls_back_in_both_clients(self):
        from mulimgviewer.browser.browser_controls import BrowserSession
        from mulimgviewer.src.config_values import ConfigurationStore

        native = self.frame()
        path = Path(self.temp.name) / 'web-session.json'
        web = BrowserSession(path, configuration_directory=self.directory)
        self.addCleanup(web.close)
        field = next(iter(native.session.exif))
        value = not native.session.exif[field]
        changes = dict(hotkeys={'pause_tasks': 'F7'}, exif_display={field: value})
        original_native = dict(native.hotkeys), native.session.exif_configuration()
        original_web = dict(web.hotkeys), web.exif_configuration()

        def apply_native():
            bindings = native.session.update_preferences(
                changes, native.hotkeys, native.get_default_hotkeys(),
                persist=native._save_session_configuration)
            native.apply_hotkeys(bindings)

        with patch.object(ConfigurationStore, 'save', side_effect=PermissionError('Settings file is locked')):
            for session, apply in ((native.session, apply_native), (web, lambda: web.preferences(changes))):
                with self.assertRaisesRegex(PermissionError, 'Settings file is locked'):
                    apply()
                self.assertTrue(session.has_status_error('Settings file is locked'))

        self.assertEqual((native.hotkeys, native.session.exif_configuration()), original_native)
        self.assertEqual((web.hotkeys, web.exif_configuration()), original_web)
        apply_native()
        web.preferences(changes)
        for document in (self.read('session_config.json'), json.loads(path.read_text(encoding='utf-8'))):
            self.assertEqual(document['hotkeys']['pause_tasks'], 'F7')
            self.assertEqual(document['exif_display'][field], value)
        self.assertFalse(native.session.has_status_error('Settings file is locked'))
        self.assertFalse(web.has_status_error('Settings file is locked'))

    def test_native_canvas_context_menu_translates_screen_and_keyboard_positions(self):
        frame = self.frame()
        viewport = frame.scrolledWindow_img
        viewport.SetClientSize((200, 120))
        canvas = frame.img_last = wx.Panel(viewport, pos=(10, 10), size=(100, 60))

        def dispatch(source, position):
            event = wx.ContextMenuEvent(wx.EVT_CONTEXT_MENU.typeId, source.GetId(), position)
            event.SetEventObject(source)
            source.GetEventHandler().ProcessEvent(event)

        with patch.object(type(frame.session), 'canvas_has_geometry', True), patch.object(frame, '_show_canvas_menu') as menu:
            clicked = canvas.ClientToScreen((7, 9))
            dispatch(canvas, clicked)
            menu.assert_called_once_with(7, 9, frame.ScreenToClient(clicked))
            menu.reset_mock()
            center = canvas.ClientToScreen((50, 30))
            dispatch(viewport, wx.DefaultPosition)
            menu.assert_called_once_with(50, 30, frame.ScreenToClient(center))
            menu.reset_mock()
            background = viewport.ClientToScreen((150, 90))
            dispatch(viewport, background)
            menu.assert_called_once_with(-1, -1, frame.ScreenToClient(background))
            menu.reset_mock()
            dispatch(frame.output_directory, wx.DefaultPosition)
            menu.assert_not_called()

    def test_downloaded_update_requires_confirmation_and_success_before_closing(self):
        from mulimgviewer.desktop.ui import main
        frame = self.frame()
        installer = Mock(path=Path("verified.exe"))
        with patch.object(main, "check_update", return_value=("v99.0.0", installer)), \
                patch.object(main.threading, "Thread") as thread, \
                patch.object(wx, "CallAfter", side_effect=lambda callback, *args: callback(*args)), \
                patch.object(wx, "MessageBox", return_value=wx.NO) as ask, \
                patch.object(frame, "Close") as close:
            MulimgViewer.check_version(frame)
            check = thread.call_args.kwargs["target"]
            check()
            self.assertIn("v99.0.0", ask.call_args.args[0])
            self.assertIsNone(frame.aboutgui)
            installer.launch.assert_not_called()
            close.assert_not_called()
            ask.return_value = wx.YES
            installer.launch.side_effect = OSError("modified")
            check()
            self.assertIn("modified", ask.call_args.args[0])
            close.assert_not_called()
            installer.launch.side_effect = None
            check()
            close.assert_called_once_with()

    def test_about_reuses_window_and_remembers_version_notification(self):
        frame = self.frame()
        frame.about_gui(None)
        first = frame.aboutgui
        frame.about_gui(None, update=True, new_version='99.1')
        frame.about_gui(None)
        self.assertIs(frame.aboutgui, first)
        self.assertIn('99.1', first.about_txt.GetValue())
        first.Close()
        self.app.Yield(True)
        frame.about_gui(None)
        self.assertIsNot(frame.aboutgui, first)
        self.assertIn('99.1', frame.aboutgui.about_txt.GetValue())

    def test_canvas_context_menu_labels_match_in_every_language(self):
        from mulimgviewer.browser.browser_controls import BrowserSession
        from mulimgviewer.src.localization import CANVAS_MENU_LABELS, LANGUAGE_INFO, catalog, set_language

        frame = self.frame()
        self.addCleanup(set_language, 'en')
        browser = BrowserSession()
        self.addCleanup(browser.close)

        title = 'This & that'
        frame.rename_edit_txt.SetValue(title)
        frame.session.boxes.append([0, 0, 12, 12])
        pointer = dict(grid=0, slot=0, revision=1, selection_revision=1, boxes=1,
                       selected_box=0, can_create_box=True, can_edit_box=True)
        event = Mock()
        event.GetPosition.return_value = (4, 5)

        for code in LANGUAGE_INFO:
            with self.subTest(language=code):
                if code != 'en':
                    for key in CANVAS_MENU_LABELS.values():
                        self.assertTrue(catalog(code).get(key), (code, key))
                set_language(code)
                labels = browser.translations(code)['canvas_menu']

                def check_menu(menu, _position):
                    items = [item for item in menu.GetMenuItems() if not item.IsSeparator()]
                    self.assertEqual(
                        [item.GetItemLabelText() for item in items],
                        [labels[action] for action in ('refresh', 'previous', 'next', 'save',
                                                       'select', 'create', 'clear')]
                        + [labels['box'] + ' (1)', labels['inject'].format(title=title)],
                    )
                    self.assertEqual(
                        [item.GetItemLabel() for item in items[-2].GetSubMenu().GetMenuItems()],
                        [labels[action].format(box=1) for action in ('move', 'delete')],
                    )

                with patch.object(frame, '_press_canvas', return_value=pointer), \
                        patch.object(frame, 'PopupMenu', side_effect=check_menu) as popup:
                    frame.on_right_click(event)
                    popup.assert_called_once()

    def test_language_menu_round_trip_keeps_control_values(self):
        from mulimgviewer.desktop.ui import localization
        frame = self.frame()
        self.addCleanup(localization.set_language, 'en')
        def choose(code):
            item = frame._language_items[code]
            frame.ProcessWindowEvent(wx.CommandEvent(wx.EVT_MENU.typeId, item.GetId()))
        frame.row_col.ChangeValue('2,3')
        frame.choice_input_mode.SetSelection(1)
        algorithms = frame.customfunc_choice.GetItems()
        self.assertTrue(frame._language_items['en'].IsChecked())
        for code in localization.LANGUAGE_INFO:
            choose(code)
            self.assertTrue(frame._language_items[code].IsChecked())
            self.assertEqual(frame.choice_input_mode.GetSelection(), 1)
            self.assertEqual(frame.video_mode.GetLabel(), localization.tr('Video mode'))
        choose('es')
        self.assertEqual(frame.video_mode.GetLabel(), 'Modo de vídeo')
        frame.save_configuration(None)
        self.assertEqual(self.read()['language'], 'es')
        choose('en')
        frame.load_configuration(None)
        self.assertEqual(frame.choice_input_mode.GetStringSelection(), 'Paralelo automático')
        choose('zh_CN')
        self.assertEqual(frame.choice_input_mode.GetStringSelection(), '自动并行')
        self.assertEqual(frame.video_mode.GetLabel(), '视频模式')
        self.assertEqual(frame.row_col.GetValue(), '2,3')
        self.assertEqual(frame.customfunc_choice.GetItems(), algorithms)
        frame.save_configuration(None)
        self.assertEqual(self.read()['language'], 'zh_CN')
        choose('en')
        frame.load_configuration(None)
        self.assertTrue(frame._language_items['zh_CN'].IsChecked())
        frame._save_session_configuration()
        reopened = self.frame()
        self.assertEqual(reopened.video_mode.GetLabel(), '视频模式')
        reopened.reset_configuration(None)
        self.assertEqual(reopened.video_mode.GetLabel(), 'Video mode')
        self.assertEqual(self.read('session_config.json')['language'], 'en')

    def test_translations_cover_messages_and_preserve_fields(self):
        from string import Formatter
        from mulimgviewer.src.localization import LANGUAGE_INFO, catalog
        formatter = Formatter()
        def fields(message):
            return sorted((name, fmt, conversion) for _, name, fmt, conversion
                          in formatter.parse(message) if name is not None)
        for code in LANGUAGE_INFO:
            if code == 'en':
                continue
            messages = catalog(code)
            self.assertEqual(messages.keys(), catalog('zh_CN').keys())
            for key, value in messages.items():
                with self.subTest(language=code, message=key):
                    self.assertTrue(value.strip())
                    self.assertEqual(fields(key), fields(value))

    def test_unknown_language_falls_back_to_english(self):
        frame = self.frame()
        saved = self.read()
        saved.update(language='unknown')
        saved['output']['row_col'] = '3,2'
        write_config(self.directory/'userdef_config.json', saved)
        frame.load_configuration(None)
        self.assertTrue(frame._language_items['en'].IsChecked())
        self.assertEqual(frame.row_col.GetValue(), '3,2')

    def test_language_switch_keeps_open_dataset_and_pending_edit(self):
        from mulimgviewer.desktop.ui import localization
        self.addCleanup(localization.set_language, 'en')
        frame = self.frame()
        source = Path(__file__).resolve().parents[1] / 'assets/images/source_001'
        self.assertTrue(frame._open_input([source], 0, video=False))
        paths = tuple(frame.session.manager.path_list)
        page = frame.session.cfg.batch_idx
        frame.row_col.ChangeValue('2,3')
        with patch.object(frame, 'refresh', side_effect=AssertionError('Unexpected refresh')):
            event = wx.CommandEvent(wx.EVT_MENU.typeId, frame._language_items['zh_CN'].GetId())
            self.assertTrue(frame.ProcessEvent(event))
        self.assertEqual(self.read('session_config.json')['language'], 'zh_CN')
        self.assertEqual(tuple(frame.session.manager.path_list), paths)
        self.assertEqual(frame.session.cfg.batch_idx, page)
        self.assertEqual(frame.row_col.GetValue(), '2,3')

    def test_open_source_editor_and_about_follow_language(self):
        from mulimgviewer.desktop.ui import localization
        from mulimgviewer.desktop.ui.dialogs.about import About
        from mulimgviewer.desktop.ui.dialogs.source_selection import PathSelectFrame
        frame = self.frame()
        picker = PathSelectFrame(frame, video=False, paths=(), open_sources=Mock())
        about = About(frame, '4.0')
        try:
            picker.paths_text.ChangeValue('D:/Example/Save')
            localization.set_language('zh_CN')
            self.assertEqual(picker.apply_button.GetLabel(), '应用并返回')
            self.assertEqual(about.GetTitle(), '关于 MulimgViewer')
            self.assertIn('维护者', about.about_txt.GetValue())
            self.assertEqual(picker.paths_text.GetValue(), 'D:/Example/Save')
            localization.set_language('en')
            self.assertEqual(picker.apply_button.GetLabel(), 'Apply and return')
            self.assertIn('Maintainer', about.about_txt.GetValue())
        finally:
            localization.set_language('en')
            about.Destroy()
            picker.Destroy()

    def test_saved_automatic_magnifier_scale_typo_is_repaired_on_load(self):
        write_config(self.directory/'userdef_config.json',{'output':{'magnifier_show_scale':'-1.-1'}})
        write_config(self.directory/'config_schema.json',{'roles_version':2})
        frame=self.frame()
        self.assertEqual(frame.magnifier_show_scale.GetValue(),'-1,-1')
        self.assertEqual(self.read()['output']['magnifier_show_scale'],'-1,-1')

    def test_auto_cache_format_round_trips_without_changing_legacy_choices(self):
        frame=self.frame()
        self.assertEqual(list(frame.cache_save_format.GetItems()),['JPG (lossy)','PNG (lossless)','Auto'])
        for value in (0,1,2):
            frame.cache_save_format.SetSelection(value)
            frame.save_configuration(None)
            self.assertEqual(self.read()['output']['cache_save_format'],value)
            frame.cache_save_format.SetSelection((value+1)%3)
            frame.load_configuration(None)
            self.assertEqual(frame.cache_save_format.GetSelection(),value)
        frame._save_session_configuration()
        self.assertEqual(self.frame().cache_save_format.GetSelection(),2)

    def test_save_format_legacy_order_migrates_once_and_new_order_round_trips(self):
        from mulimgviewer.src.config_values import read_config
        self.directory.mkdir()
        for old,current in ((0,1),(1,2),(2,0)):
            for flat in (False,True):
                path=self.directory/f'legacy_{old}_{flat}.json'
                value={'save_format':old} if flat else {'output':{'save_format':old}}
                path.write_text(json.dumps(value),encoding='utf-8')
                migrated=read_config(path)
                self.assertEqual(migrated['output']['save_format'],current)
                write_config(path,migrated)
                self.assertEqual(read_config(path)['output']['save_format'],current)
        for current in (0,1,2):
            path=self.directory/f'new_{current}.json'
            write_config(path,{'output':{'save_format':current}})
            self.assertEqual(read_config(path)['output']['save_format'],current)

    def frame(self, **options):
        frame = ConfigurationViewer(None, cache_root=Path('cache_frames'), **options)
        frame.Hide()
        self.frames.append(frame)
        return frame

    def tearDown(self):
        for frame in self.frames:
            frame._is_closing = True
            frame.play_timer.Stop()
            frame._cancel_pending_frame_wait()
            frame.session.image_pipeline.close()
            pipeline = frame.session.image_pipeline
            for pool in (pipeline.coordinator, pipeline.pool, pipeline.display, *pipeline.retired_pools):
                if pool:
                    pool.shutdown(wait=True)
            frame.session.resource_monitor.close()
            frame.session.resource_monitor.thread.join(timeout=2)
            frame.session.memory_reclaimer.close()
            frame.session.memory_reclaimer.executor.shutdown(wait=True)
            vm = frame.session.video_pipeline
            vm._cache_executor.shutdown(wait=True)
            vm.shutdown()
            for pool in (vm.executor, vm.stitch_executor, vm._maintenance_executor, vm._display_executor):
                pool.shutdown(wait=True)
            pipeline.processing.cleanup_future.result(timeout=5)
            frame.Destroy()
        self.app.Yield(True)
        self.config_patch.stop()
        self.patch.stop()
        os.chdir(self.previous)
        self.temp.cleanup()

    def read(self, name='userdef_config.json'):
        return json.loads((self.directory / name).read_text(encoding='utf-8'))

    def test_jpeg_quality_is_discovered_saved_loaded_and_reset(self):
        frame=self.frame()
        self.assertEqual(frame.save_quality.GetValue(),100)
        frame.save_quality.SetValue(67);frame.save_configuration(None)
        self.assertEqual(self.read()['output']['save_quality'],67)
        frame.save_quality.SetValue(12);frame.load_configuration(None)
        self.assertEqual(frame.save_quality.GetValue(),67)
        frame.reset_configuration(None)
        self.assertEqual(frame.save_quality.GetValue(),100)

    def test_auto_row_col_configuration_survives_startup_before_an_input_is_loaded(self):
        write_config(self.directory/'config_schema.json',{'roles_version':2})
        write_config(self.directory/'userdef_config.json',{'output':{'video_mode':True,'row_col':'-1,-1'}})
        frame=self.frame()
        self.assertEqual(frame.row_col.GetValue(),'-1,-1')
        self.assertIn('Ready',frame.main_status_bar.GetStatusText(0))
        frame.save_configuration(None)
        self.assertEqual(self.read()['output']['row_col'],'-1,-1')

    def test_startup_status_explains_both_image_and_video_modes_without_touching_output(self):
        write_config(self.directory/'config_schema.json',{'roles_version':2})
        for video in (False,True):
            write_config(self.directory/'session_config.json',{'output':{'video_mode':video,'choice_input_mode':1}})
            frame=self.frame();bar=frame.main_status_bar
            self.assertEqual(bar.GetStatusText(0),('Video' if video else 'Image')+' | Ready')
            self.assertIn('please select',bar.GetStatusText(2))
            self.assertIn('Parallel auto',bar.GetStatusText(2))
            self.assertEqual(bar.GetStatusText(3),'Output: not set')

    def test_first_launch_creates_both_files_from_gui(self):
        frame = self.frame()
        saved, factory = self.read(), self.read('default_config.json')
        self.assertEqual(saved, factory)
        for key in ('video_mode', 'interval', 'skip_frames', 'power_mode', 'cache_frames',
                    'zoom_match_aspect', 'title_position', 'colourPicker_gap'):
            self.assertIn(key, saved['output'])
        self.assertFalse(saved['output']['video_mode'])
        self.assertEqual(saved['output']['interval'], '1.0')
        self.assertNotIn('slider_value', saved['output'])
        self.assertEqual(saved['output']['choice_input_mode'],0)
        self.assertEqual(frame.choice_input_mode.GetStringSelection(),'Sequential')
        self.assertNotIn('custom_algorithm_input', saved['output'])
        self.assertEqual(frame.session.cfg.video_mode, frame.video_mode.GetValue())

    def test_video_mode_save_then_restart_restores_ui_runtime_and_path_selection(self):
        frame = self.frame()
        frame.video_mode.SetValue(True)
        frame.on_enable_video_mode(None)
        frame.interval.ChangeValue('0.12')
        frame._interval_user_edited = True
        frame.row_col13.ChangeValue('3')
        frame.save_configuration(None)
        self.assertTrue(self.read()['output']['video_mode'])
        self.assertEqual(self.read()['output']['skip_frames'], '3')
        frame._save_session_configuration()
        restarted = self.frame()
        self.assertTrue(restarted.video_mode.GetValue())
        self.assertTrue(restarted.session.cfg.video_mode)
        self.assertTrue(frame.session.input_video_mode)
        self.assertEqual(restarted.session.cfg.manual_interval, .12)
        self.assertEqual(restarted.session.cfg.skip_frames, 3)

    def test_existing_values_preserved_missing_values_added_to_both_files(self):
        write_config(self.directory / 'default_config.json', {
            'output': {'row_col': '4,6', 'power_mode': 4},
            'exif_display': {'Make': False}, 'window_state': {'w': 900}, 'future': {'x': 2}})
        write_config(self.directory / 'userdef_config.json', {'output': {'row_col': '2,2'}})
        frame = self.frame()
        self.assertEqual(frame.row_col.GetValue(), '4,6')
        self.assertEqual(frame.session.cfg.power_mode, 4)
        self.assertEqual(self.read()['future'], {'x': 2})
        self.assertEqual(self.read()['exif_display'], {'Make': False})
        for name in ('default_config.json', 'userdef_config.json'):
            self.assertIn('video_mode', self.read(name)['output'])
        self.assertEqual(self.read('default_config.json')['output']['row_col'], '2,2')
        frame.save_configuration(None)
        self.assertEqual(self.read()['window_state'], {'w': 900, 'sidebar_width_dip': None})

    def test_reset_uses_factory_values_and_persists_them(self):
        frame = self.frame()
        factory = self.read('default_config.json')
        frame.video_mode.SetValue(True)
        frame.on_enable_video_mode(None)
        frame.row_col.ChangeValue('10,10')
        frame.choice_input_mode.SetSelection(2)
        frame.save_configuration(None)
        snapshot = self.read()
        frame.reset_configuration(None)
        self.assertEqual(self.read(), snapshot)
        self.assertEqual(frame.choice_input_mode.GetStringSelection(),'Sequential')
        self.assertEqual(self.read('session_config.json')['output']['choice_input_mode'],0)
        self.assertEqual(self.read('session_config.json'), factory)
        self.assertFalse(frame.video_mode.GetValue())
        self.assertFalse(frame.session.cfg.video_mode)
        self.assertFalse(frame.session.input_video_mode)
        self.assertEqual(frame.row_col.GetValue(), factory['output']['row_col'])
        restarted = self.frame()
        self.assertFalse(restarted.video_mode.GetValue())
        self.assertEqual(restarted.choice_input_mode.GetSelection(),0)

    def test_load_restores_saved_values_without_saving_current_edits(self):
        frame = self.frame()
        frame.row_col.ChangeValue('4,6')
        frame.save_configuration(None)
        saved = self.read()
        frame.row_col.ChangeValue('10,10')
        frame.load_configuration(None)
        self.assertEqual(frame.row_col.GetValue(), '4,6')
        self.assertEqual(self.read(), saved)

    def test_new_gui_control_is_added_without_replacing_existing_defaults(self):
        frame = self.frame()
        original = self.read('default_config.json')['output']['row_col']
        defaults = dict(frame._gui_config_defaults, new_checkbox=True)
        synchronize(self.directory, defaults, frame.get_default_hotkeys())
        for name in ('default_config.json', 'userdef_config.json'):
            self.assertTrue(self.read(name)['output']['new_checkbox'])
        self.assertEqual(self.read('default_config.json')['output']['row_col'], original)

    def test_legacy_aliases_migrate_and_partial_config_does_not_crash(self):
        write_config(self.directory / 'default_config.json', {'output': {
            'm_checkBox33': True, 'row_col12': '5', 'row_col1': '.2', 'row_col13': '2'}})
        frame = self.frame()
        self.assertTrue(frame.session.cfg.video_mode)
        self.assertEqual(frame.session.cfg.cache_num, 5)
        self.assertEqual(frame.session.cfg.skip_frames, 2)
        self.assertEqual(frame.session.cfg.manual_interval, .2)
        self.assertTrue(self.read()['output']['video_mode'])
        frame.save_configuration(None)
        self.assertEqual(self.read()['output']['cache_frames'], '5')

    def test_title_auto_editability_tracks_startup_click_load_reset_and_restart(self):
        write_config(self.directory/'config_schema.json',{'roles_version':2})
        write_config(self.directory/'default_config.json',{'output':{'title_auto':True}})
        write_config(self.directory/'userdef_config.json',{'output':{
            'title_auto':False,'title_show_parent':True,'title_show_name':False,'title_position':2}})
        frame=self.frame()
        controls=(frame.title_down_up,frame.title_show_parent,frame.title_show_name,
                  frame.title_show_suffix,frame.title_show_prefix,frame.title_position,frame.title_exif,
                  frame.rename,frame.rename_edit_txt)
        self.assertFalse(frame.title_auto.GetValue())
        self.assertTrue(all(control.IsEnabled() for control in controls))
        self.assertTrue(frame.title_show_parent.GetValue())
        self.assertFalse(frame.title_show_name.GetValue())
        self.assertEqual(frame.title_position.GetSelection(),2)
        values=[control.GetSelection() if isinstance(control,wx.Choice) else control.GetValue() for control in controls]
        for auto in (True,False,True):
            frame.title_auto.SetValue(auto)
            event=wx.CommandEvent(wx.EVT_CHECKBOX.typeId,frame.title_auto.GetId())
            event.SetEventObject(frame.title_auto)
            with patch.object(frame,'refresh') as refresh:
                frame.title_auto.GetEventHandler().ProcessEvent(event)
                refresh.assert_not_called()
            self.assertTrue(all(control.IsEnabled()==(not auto) for control in controls))
            self.assertEqual([control.GetSelection() if isinstance(control,wx.Choice) else control.GetValue() for control in controls],values)
        frame.load_configuration(None)
        self.assertFalse(frame.title_auto.GetValue())
        self.assertTrue(all(control.IsEnabled() for control in controls))
        frame.reset_configuration(None)
        self.assertTrue(frame.title_auto.GetValue())
        self.assertTrue(all(not control.IsEnabled() for control in controls))
        frame.title_auto.SetValue(False)
        frame._save_session_configuration()
        restarted=self.frame()
        self.assertFalse(restarted.title_auto.GetValue())
        self.assertTrue(restarted.title_exif.IsEnabled())
        self.assertTrue(restarted.title_position.IsEnabled())

    def test_renamed_title_controls_restore_existing_config_and_round_trip(self):
        write_config(self.directory/'default_config.json',{'output':{
            'title_show_rename':True,'title_rename_text':'Saved title'}})
        frame=self.frame()
        self.assertTrue(frame.rename.GetValue())
        self.assertEqual(frame.rename_edit_txt.GetValue(),'Saved title')
        self.assertFalse(hasattr(frame,'m_checkBox31'))
        self.assertFalse(hasattr(frame,'m_textCtrl16'))
        frame.rename.SetValue(False);frame.rename_edit_txt.ChangeValue('New title')
        frame.save_configuration(None);frame.load_configuration(None)
        self.assertFalse(frame.rename.GetValue())
        self.assertEqual(frame.rename_edit_txt.GetValue(),'New title')

    def test_corrupt_json_preserved_and_recovered_from_gui_defaults(self):
        self.directory.mkdir()
        (self.directory / 'default_config.json').write_text('{broken', encoding='utf-8')
        frame = self.frame()
        backups = list(self.directory.glob('default_config.json.invalid-*.bak'))
        self.assertEqual(len(backups), 1)
        self.assertEqual(backups[0].read_text(encoding='utf-8'), '{broken')
        self.assertEqual(self.read()['output']['video_mode'], False)
        self.assertEqual(frame.session.cfg.power_mode, 2)

    def test_flat_legacy_config_preserves_hotkeys_and_extra_sections(self):
        write_config(self.directory / 'default_config.json', {
            'row_col': '2,3', 'hotkeys': {'next_img': 'CTRL+J'},
            'exif_display': {'Make': False}})
        frame = self.frame()
        self.assertEqual(frame.row_col.GetValue(), '2,3')
        self.assertEqual(frame.hotkeys['next_img'], 'CTRL+J')
        self.assertEqual(self.read()['exif_display'], {'Make': False})

    def test_auto_pacing_does_not_replace_saved_manual_interval(self):
        frame = self.frame()
        frame.video_mode.SetValue(True)
        frame.on_enable_video_mode(None)
        frame.interval.ChangeValue('0.01')
        frame._interval_user_edited = True
        frame._commit_interval_control()
        for period, displayed in ((.3, '0.3'), (.3001, '0.301')):
            with self.subTest(period=period):
                frame.session.cfg.interval = frame.session.cfg.interval_recommend = period
                frame.interval.ChangeValue(displayed)
                frame.save_configuration(None)
                self.assertEqual(self.read()['output']['interval'], '0.01')

        frame._interval_user_edited = True
        frame.save_configuration(None)
        self.assertEqual(self.read()['output']['interval'], '0.301')

    def test_future_gui_control_is_discovered_and_synced_to_both_configs(self):
        frame = self.frame()
        from mulimgviewer.desktop.ui.layouts.main_gui import MulimgViewerGui
        initialize = MulimgViewerGui.__init__
        def upgraded(owner, *args, **kwargs):
            initialize(owner, *args, **kwargs)
            owner.future_option = wx.CheckBox(owner.scrolledWindow_set, label='Future option')
            owner.future_option.SetValue(True)
        with patch.object(MulimgViewerGui, '__init__', upgraded):
            upgraded_frame = self.frame()
        self.assertTrue(upgraded_frame.future_option.GetValue())
        for name in ('default_config.json', 'userdef_config.json'):
            self.assertTrue(self.read(name)['output']['future_option'])

    def test_legacy_roles_are_swapped_once_and_never_swap_back(self):
        write_config(self.directory / 'default_config.json', {'output': {'row_col': '4,6', 'video_mode': True}})
        write_config(self.directory / 'userdef_config.json', {'output': {'row_col': '2,2', 'video_mode': False}})
        first = self.frame()
        self.assertEqual(first.row_col.GetValue(), '4,6')
        self.assertTrue(first.session.cfg.video_mode)
        self.assertEqual(self.read('default_config.json')['output']['row_col'], '2,2')
        saved = self.read()
        restarted = self.frame()
        self.assertEqual(self.read(), saved)
        self.assertTrue(restarted.session.cfg.video_mode)
        self.assertFalse((self.directory / '.config_roles_migration.json').exists())

    def test_interrupted_role_migration_resumes_without_losing_either_document(self):
        write_config(self.directory / 'default_config.json', {'output': {'row_col': '4,6'}})
        write_config(self.directory / 'userdef_config.json', {'output': {'row_col': '2,2'}})
        replace = os.replace
        def interrupted(source, destination):
            if Path(destination).name == 'userdef_config.json':
                raise OSError('interrupted migration')
            return replace(source, destination)
        with patch('mulimgviewer.src.config_values.os.replace', side_effect=interrupted):
            with self.assertRaises(OSError):
                migrate_config_roles(self.directory)
        self.assertTrue((self.directory / '.config_roles_migration.json').exists())
        frame = self.frame()
        self.assertEqual(frame.row_col.GetValue(), '4,6')
        self.assertEqual(self.read('default_config.json')['output']['row_col'], '2,2')
        self.assertFalse((self.directory / '.config_roles_migration.json').exists())

    def test_desktop_setting_edit_saves_draft_without_applying_it(self):
        from time import monotonic

        frame = self.frame()
        manual = self.read()
        applied = frame.session.options['row_col']
        frame.row_col.SetValue('7,8')
        self.assertIsNotNone(frame._configuration_draft_timer)
        frame.row_col.SetValue('8,9')
        deadline = monotonic() + 5

        def check():
            if frame._configuration_draft_timer is None or monotonic() >= deadline:
                self.app.ExitMainLoop()
            else:
                wx.CallLater(10, check)

        wx.CallAfter(check)
        self.app.MainLoop()
        self.assertIsNone(frame._configuration_draft_timer)
        self.assertEqual(self.read('session_config.json')['output']['row_col'], '8,9')
        self.assertEqual(frame.session.configuration_values()['row_col'], '8,9')
        self.assertEqual(frame.session.options['row_col'], applied)
        self.assertEqual(self.read(), manual)
        self.assertEqual(frame.main_status_bar.GetStatusText(2), 'Settings changed; refresh to apply')
        frame.refresh(None)
        self.assertNotEqual(frame.main_status_bar.GetStatusText(2), 'Settings changed; refresh to apply')

    def test_exit_without_manual_save_restores_latest_parameters(self):
        frame = self.frame()
        manual = self.read()
        frame.row_col.ChangeValue('7,8')
        frame.choice_input_mode.SetSelection(2)
        frame.power_mode.SetSelection(3)
        frame.cache_frames.ChangeValue('5')
        frame.video_mode.SetValue(True)
        frame.on_enable_video_mode(None)
        frame.interval.ChangeValue('.02')
        frame._interval_user_edited = True
        frame._save_session_configuration()
        frame._save_window_state()
        self.assertEqual(self.read(), manual)
        restarted = self.frame()
        self.assertEqual(restarted.row_col.GetValue(), '7,8')
        self.assertEqual(restarted.choice_input_mode.GetSelection(),2)
        self.assertEqual(self.read('session_config.json')['output']['choice_input_mode'],2)
        self.assertEqual(restarted.session.cfg.power_mode, 4)
        self.assertEqual(restarted.session.cfg.cache_num, 5)
        self.assertTrue(restarted.session.cfg.video_mode)
        self.assertEqual(restarted.session.cfg.manual_interval, .02)
        self.assertIn('window_state', self.read('session_config.json'))

    def test_manual_snapshot_survives_later_edits_exit_restart_and_load(self):
        frame = self.frame()
        frame.row_col.ChangeValue('4,6')
        frame.choice_input_mode.SetSelection(1)
        frame.save_configuration(None)
        manual = self.read()
        frame.row_col.ChangeValue('10,10')
        frame.choice_input_mode.SetSelection(3)
        frame._save_session_configuration()
        restarted = self.frame()
        self.assertEqual(restarted.row_col.GetValue(), '10,10')
        self.assertEqual(restarted.choice_input_mode.GetSelection(),3)
        self.assertEqual(self.read(), manual)
        restarted.load_configuration(None)
        self.assertEqual(restarted.row_col.GetValue(), '4,6')
        self.assertEqual(restarted.choice_input_mode.GetSelection(),1)
        self.assertEqual(self.read(), manual)
        restarted._save_session_configuration()
        self.assertEqual(self.frame().row_col.GetValue(), '4,6')

    def test_close_calls_session_save_without_calling_manual_save(self):
        frame = self.frame()
        with patch.object(frame, '_save_session_configuration') as automatic, \
                patch.object(frame, 'save_configuration') as manual, \
                patch.object(frame, '_save_window_state'), \
                patch.object(frame.session.video_pipeline, 'shutdown'), \
                patch.object(frame.session, 'close'), \
                patch.object(frame, 'Destroy'), patch('wx.Exit'):
            frame.close(None)
        automatic.assert_called_once_with()
        manual.assert_not_called()

    def test_latest_session_new_gui_values_are_also_backfilled(self):
        frame = self.frame()
        defaults = dict(frame._gui_config_defaults, new_option=True)
        synchronize(self.directory, defaults, frame.get_default_hotkeys())
        self.assertTrue(self.read('session_config.json')['output']['new_option'])

    def test_generated_gui_buttons_and_video_checkbox_bind_mixin_handlers(self):
        frame = self.frame()
        def click(control, event_type=wx.EVT_BUTTON):
            event = wx.CommandEvent(event_type.typeId, control.GetId())
            event.SetEventObject(control)
            self.assertTrue(control.GetEventHandler().ProcessEvent(event))
        frame.video_mode.SetValue(True)
        click(frame.video_mode, wx.EVT_CHECKBOX)
        self.assertTrue(frame.session.cfg.video_mode)
        frame.row_col.ChangeValue('4,6')
        click(frame.save_config_button)
        self.assertEqual(self.read()['output']['row_col'], '4,6')
        frame.row_col.ChangeValue('10,10')
        click(frame.load_config_button)
        self.assertEqual(frame.row_col.GetValue(), '4,6')
        click(frame.reset_config_button)
        self.assertEqual(frame.row_col.GetValue(), self.read('default_config.json')['output']['row_col'])
        self.assertEqual(self.read()['output']['row_col'], '4,6')
        self.assertFalse(frame.session.cfg.video_mode)

    def test_atomic_save_failure_preserves_original_and_removes_temporary(self):
        frame = self.frame()
        path = self.directory / 'userdef_config.json'
        original = path.read_bytes()
        with patch('mulimgviewer.src.config_values.os.replace', side_effect=OSError('blocked')):
            with self.assertRaises(OSError):
                write_config(path, {'output': {'video_mode': True}})
        self.assertEqual(path.read_bytes(), original)
        self.assertFalse(list(self.directory.glob('*.tmp')))

    def test_rebound_shortcut_help_matches_both_clients_in_every_language(self):
        from mulimgviewer.browser.browser_controls import BrowserSession
        from mulimgviewer.desktop.ui import localization
        from mulimgviewer.src.languages import LANGUAGE_INFO
        from mulimgviewer.src.localization import catalog

        frame = self.frame()
        browser = BrowserSession()
        self.addCleanup(browser.close)
        self.addCleanup(localization.set_language, 'en')
        requested = dict(frame.hotkeys, next_img='CTRL+J', last_img='CTRL+K', refresh='F6',
                         pause_tasks='F7', save_img='CTRL+U')
        frame.apply_hotkeys(requested)
        browser.preferences({'hotkeys': requested})
        for code in LANGUAGE_INFO:
            with self.subTest(language=code):
                localization.set_language(code)
                hints = browser.translations(code)['shortcut_help']
                frame._present_export_feedback()
                ordinary = ('previous', 'next', 'apply', 'play', 'save', 'auto_save_all')
                native = (frame.left_arrow_button, frame.right_arrow_button, frame.refresh_button,
                          frame.play, frame.save_butoon, frame.auto_save_all)
                self.assertEqual([control.GetToolTipText() for control in native], [hints[key] for key in ordinary])
                self.assertEqual(frame.settings_apply_hint.GetLabel(), hints['settingsApplyHint'])
                for label, shortcut in zip((*ordinary, 'settingsApplyHint', 'resumeSave'),
                                           ('Ctrl+K', 'Ctrl+J', 'F6', 'F7', 'Ctrl+U', 'F7', 'F6', 'Ctrl+U')):
                    self.assertIn(shortcut, hints[label])
                self.assertIn('F7', hints['save'])
                for label in ('save', 'auto_save_all', 'resumeSave'):
                    self.assertNotIn('Esc', hints[label])
                    self.assertNotIn('Ctrl+S', hints[label])
                if code != 'en':
                    self.assertTrue(catalog(code)['Play / pause. {shortcut} pauses playback.'])

    def test_save_help_tracks_rebinding_during_a_paused_export(self):
        from mulimgviewer.browser.browser_controls import BrowserSession
        from mulimgviewer.desktop.ui import localization

        frame = self.frame()
        browser = BrowserSession()
        self.addCleanup(browser.close)
        browser.translations(localization.current_language())
        hints = browser.preferences({})['shortcut_help']
        self.assertIn('Ctrl+S', hints['save'])
        self.assertIn('Esc', hints['auto_save_all'])
        paused = dict(frame.session.export_state(), active=True, resumable=True)
        with patch.object(frame.session, 'export_state', return_value=paused):
            frame._present_export_feedback()
            self.assertEqual(frame.save_butoon.GetToolTipText(), hints['resumeSave'])
            self.assertTrue(frame.save_butoon.IsEnabled())
            bindings = dict(frame.hotkeys, save_img='F6', pause_tasks='F7')
            frame.apply_hotkeys(bindings)
            hints = browser.preferences({'hotkeys': bindings})['shortcut_help']
            self.assertEqual(frame.save_butoon.GetToolTipText(), hints['resumeSave'])
            self.assertIn('F6', hints['resumeSave'])
            self.assertIn('F7', frame.auto_save_all.GetToolTipText())
            paused['resumable'] = False
            frame._present_export_feedback()
            self.assertFalse(frame.save_butoon.IsEnabled())
            self.assertEqual(frame.save_butoon.GetToolTipText(), hints['save'])
        frame._present_export_feedback()
        self.assertTrue(frame.save_butoon.IsEnabled())
        self.assertEqual(frame.save_butoon.GetToolTipText(), hints['save'])

    def test_text_and_value_controls_keep_their_own_editing_shortcuts(self):
        from mulimgviewer.browser.browser_controls import BrowserSession

        frame = self.frame()
        browser = BrowserSession()
        self.addCleanup(browser.close)
        bindings = dict(frame.hotkeys, next_img='J', last_img='SHIFT+K')
        frame.apply_hotkeys(bindings)
        info = browser.preferences({'hotkeys': bindings})['edit_menu']
        self.assertEqual(info['menu_next']['editor_scope'], 'text')
        self.assertEqual(info['menu_last']['editor_scope'], 'text')
        self.assertEqual(info['menu_left']['editor_scope'], 'editor')
        self.assertEqual(browser.form_layout()['menu_shortcuts']['menu_open_auto']['editor_scope'], 'text')

        frame._set_accelerator_focus(frame.row_col)
        for menu in (frame.menu_next, frame.menu_last, frame.menu_open_auto, frame.menu_left):
            self.assertIsNone(menu.GetAccel())
        frame._set_accelerator_focus(frame.power_mode)
        self.assertIsNotNone(frame.menu_next.GetAccel())
        self.assertIsNotNone(frame.menu_open_auto.GetAccel())
        self.assertIsNone(frame.menu_left.GetAccel())
        frame._set_accelerator_focus(frame.scrolledWindow_img)
        self.assertEqual(frame.menu_left.GetAccel().GetKeyCode(), wx.WXK_LEFT)

    def test_text_editing_disables_native_menu_keys_and_restores_image_navigation(self):
        frame = self.frame()
        with patch('wx.Window.FindFocus', return_value=frame.gap):
            frame.apply_hotkeys(frame.get_default_hotkeys())
        self.assertTrue(frame._editing_accelerators)
        self.assertTrue(frame.GetAcceleratorTable().IsOk())
        # Refresh/save/pause stay available while native cursor/delete keys
        # belong to the editor, including menu-derived accelerators.
        self.assertEqual(frame.menu_refresh.GetAccel().GetKeyCode(), ord('R'))
        self.assertEqual(frame.menu_save.GetAccel().GetKeyCode(), ord('S'))
        for menu in (frame.menu_left, frame.menu_right, frame.menu_up, frame.menu_down, frame.menu_delete_box):
            self.assertIsNone(menu.GetAccel())
        with patch('wx.Window.FindFocus', return_value=frame.scrolledWindow_img):
            frame._sync_accelerator_focus()
        self.assertFalse(frame._editing_accelerators)
        self.assertTrue(frame.GetAcceleratorTable().IsOk())
        self.assertEqual(frame.menu_left.GetAccel().GetKeyCode(), wx.WXK_LEFT)
        self.assertEqual(frame.menu_right.GetAccel().GetKeyCode(), wx.WXK_RIGHT)

    def test_switching_editors_and_reloading_hotkeys_keeps_editing_keys_available(self):
        frame = self.frame()
        event = Mock()
        frame.disable_accel(event)
        with patch('wx.CallAfter', side_effect=lambda handler: handler()), \
                patch('wx.Window.FindFocus', return_value=frame.row_col):
            frame.enable_accel(event)
            frame.apply_hotkeys(dict(frame.hotkeys, move_left='ALT+LEFT'))
        self.assertTrue(frame._editing_accelerators)
        self.assertIsNone(frame.menu_left.GetAccel())
        with patch('wx.Window.FindFocus', return_value=frame.scrolledWindow_img):
            frame._sync_accelerator_focus()
        self.assertIn('\tAlt+Left', frame.menu_left.GetItemLabel())
        self.assertEqual(frame.menu_left.GetAccel().GetFlags(), wx.ACCEL_ALT)

    def test_clicking_image_viewport_exits_editor_even_before_images_are_loaded(self):
        frame = self.frame()
        with patch.object(frame.scrolledWindow_img, 'SetFocus') as focus:
            frame.img_left_click(Mock())
        focus.assert_called_once_with()


if __name__ == '__main__':
    unittest.main()
