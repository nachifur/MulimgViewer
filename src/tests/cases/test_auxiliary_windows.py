"""About and manual-source windows: layout, editing, apply/cancel and mode safety."""
import platform
from importlib.metadata import PackageNotFoundError
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'src'))
import wx
from mulimgviewer.desktop.ui.dialogs.about import About
from mulimgviewer.desktop.ui.localization import current_language, set_language
from mulimgviewer.desktop.ui.dialogs.source_selection import PathSelectFrame
from mulimgviewer.desktop.ui.dialogs.virtual_index_list import VirtualIndexList
from mulimgviewer.src.languages import LANGUAGE_INFO
from mulimgviewer.src.localization import catalog


class AuxiliaryWindowTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.app = wx.App.Get() or wx.App(False)

    def setUp(self):
        self.windows = []
        self.temporary = tempfile.TemporaryDirectory()
        self.root = Path(self.temporary.name)

    def tearDown(self):
        for window in self.windows:
            if not window.IsBeingDeleted():
                window.Destroy()
        self.app.Yield(True)
        self.temporary.cleanup()

    def selector(self, *, video=False, paths=()):
        callback = Mock(side_effect=lambda paths, completed: completed(True))
        frame = PathSelectFrame(None, video=video, paths=paths, open_sources=callback)
        self.windows.append(frame)
        return frame, callback

    def folder(self, name):
        path = self.root / name
        path.mkdir()
        return str(path)

    def test_about_shows_actual_runtime_and_read_only_copyable_details(self):
        with patch('mulimgviewer.src.utils.package_version', side_effect=PackageNotFoundError('wxPython')):
            frame = About(None, 'test-version')
        self.windows.append(frame)
        text = frame.about_txt.GetValue()
        for value in ('test-version', platform.python_version(), platform.system(), wx.VERSION_STRING):
            self.assertIn(value, text)
        contact = 'nachifur@qq.com'
        style = wx.richtext.RichTextAttr()
        self.assertTrue(frame.about_txt.GetStyle(text.index(contact), style))
        self.assertEqual(style.GetURL(), f'mailto:{contact}')
        self.assertFalse(frame.about_txt.IsEditable())
        for width in (700, 1100, 700):
            frame.SetSize((width, 500))
            frame.Layout()
            self.app.Yield(True)
            for link in (frame.project_link, frame.license_link, frame.releases_link, frame.documentation_link):
                self.assertLessEqual(link.GetSize().width, link.GetEffectiveMinSize().width + 2)
        self.assertEqual(frame.project_link.GetURL(), 'https://github.com/nachifur/MulimgViewer')
        frame.about_txt.SetSelection(0, 7)
        self.assertTrue(frame.about_txt.GetStringSelection())

    def test_about_documentation_link_follows_interface_language(self):
        frame = About(None, 'test')
        self.windows.append(frame)
        previous = current_language()
        try:
            for code in ('zh_CN', 'en'):
                set_language(code)
                self.assertEqual(frame.documentation_link.GetURL(), LANGUAGE_INFO[code][1])
                self.assertEqual(frame.documentation_link.GetLabel(),
                                 catalog(code).get('Documentation', 'Documentation'))
        finally:
            set_language(previous)

    def test_about_description_and_formats_use_the_same_labeled_format(self):
        frame = About(None, 'test')
        self.windows.append(frame)
        text = frame.about_txt.GetValue()
        for label in ('Description', 'Image formats', 'Video decoding'):
            self.assertIn(label + ': ', text)
            style = wx.richtext.RichTextAttr()
            self.assertTrue(frame.about_txt.GetStyle(text.index(label + ': '), style))
            self.assertEqual(style.GetFontWeight(), wx.FONTWEIGHT_BOLD)
        self.assertNotIn('\n\nCompare', text)

    def test_selector_uses_one_hint_for_mode_and_validation_without_a_menu(self):
        frame, callback = self.selector()
        self.assertIsNone(frame.GetMenuBar())
        self.assertIn('Esc', frame.cancel_button.GetToolTip().GetTip())
        self.assertIn('Ctrl+Enter', frame.apply_button.GetToolTip().GetTip())
        for name in ('source_heading', 'selection_feedback', 'selection_menu_bar'):
            self.assertFalse(hasattr(frame, name))
        self.assertIn('folder per line', frame.source_hint.GetLabel())
        video_frame, callback = self.selector(video=True)
        self.assertIn('video per line', video_frame.source_hint.GetLabel())
        # An accelerator must not apply or close an empty list.
        event = wx.CommandEvent(wx.wxEVT_MENU, video_frame.apply_button.GetId())
        event.SetEventObject(video_frame)
        video_frame.GetEventHandler().ProcessEvent(event)
        callback.assert_not_called()

    def test_about_title_style_and_compact_size_follow_fbp(self):
        frame = About(None, 'test')
        self.windows.append(frame)
        self.assertFalse(hasattr(frame, 'product_subtitle'))
        self.assertEqual(frame.product_title.GetFont().GetPointSize(), 14)
        self.assertEqual(frame.product_title.GetFont().GetWeight(), wx.FONTWEIGHT_BOLD)
        self.assertEqual(frame.Size.height, 380)
        self.assertEqual(frame.GetMinSize().height, 280)

    def test_about_update_highlights_release_without_a_red_background(self):
        frame = About(None, '1.0', update=True, new_version='2.0')
        self.windows.append(frame)
        self.assertIn('New version available: 2.0', frame.about_txt.GetValue())
        self.assertEqual(frame.releases_link.GetLabel(), 'Get new version')
        self.assertNotEqual(frame.releases_link.GetBackgroundColour(), wx.Colour(255, 0, 0))

    def test_about_preserves_selected_details_when_update_notice_changes(self):
        frame = About(None, '1.0')
        self.windows.append(frame)
        detail = '1.0'
        start = frame.about_txt.GetValue().index(detail)
        frame.about_txt.SetSelection(start, start + len(detail))
        for version in ('2.0', '2026.12.03'):
            frame.show_available_update(version)
            self.assertIn(f'New version available: {version}', frame.about_txt.GetValue())
            self.assertEqual(frame.about_txt.GetStringSelection(), detail)

    def test_about_details_grow_and_footer_remains_visible(self):
        frame = About(None, 'test')
        self.windows.append(frame)
        heights = []
        for size in ((440, 340), (700, 560), (480, 360)):
            frame.SetClientSize(size);frame.Layout()
            heights.append(frame.about_txt.Size.height)
            self.assertLessEqual(frame.close_button.Position.y + frame.close_button.Size.height, frame.ClientSize.height)
            self.assertLessEqual(frame.about_txt.Position.x + frame.about_txt.Size.width, frame.ClientSize.width)
        self.assertGreater(heights[1], heights[0])
        self.assertLess(heights[2], heights[1])

    def test_selector_editor_grows_and_shrinks_without_covering_footer(self):
        frame, _ = self.selector()
        heights = []
        for size in ((460, 340), (760, 600), (500, 360)):
            frame.SetClientSize(size);frame.Layout()
            heights.append(frame.paths_text.Size.height)
            self.assertLessEqual(frame.apply_button.Position.y + frame.apply_button.Size.height, frame.ClientSize.height)
            self.assertLessEqual(frame.paths_text.Position.x + frame.paths_text.Size.width, frame.ClientSize.width)
        self.assertGreater(heights[1], heights[0])
        self.assertLess(heights[2], heights[1])

    def test_pasted_bom_does_not_count_as_a_source(self):
        frame, callback = self.selector()
        frame.paths_text.SetValue(' \ufeff \x1f')
        self.assertFalse(frame.apply_button.IsEnabled())
        self.assertEqual(frame.source_count.GetLabel(), '0 sources')

        frame.paths_text.SetValue(' \ufeff  C:/one \n\ufeff\n"C:/two"\nC:/one')
        self.assertEqual(frame.source_count.GetLabel(), '3 sources')
        frame.on_apply(None)
        self.assertEqual(callback.call_args.args[0], ['C:/one', 'C:/two', 'C:/one'])

    def test_empty_list_disables_destructive_actions_and_shows_count(self):
        frame, _ = self.selector()
        self.assertEqual(frame.source_count.GetLabel(), '0 sources')
        self.assertFalse(frame.apply_button.IsEnabled())
        self.assertFalse(frame.button_clear_all.IsEnabled())
        frame.refresh_txt([self.folder('a')])
        self.assertEqual(frame.source_count.GetLabel(), '1 source')
        self.assertTrue(frame.apply_button.IsEnabled())
        frame.clear_last_path(None)
        self.assertEqual(frame.source_count.GetLabel(), '0 sources')

    def test_pasted_paths_keep_order_trim_quotes_and_preserve_duplicates(self):
        frame, callback = self.selector()
        first, second = self.folder('first'), self.folder('second')
        frame.paths_text.SetValue(f'  "{second}"  \n\n{first}\n{second}\n')
        self.assertEqual(frame._paths(), [second, first, second])
        frame.on_apply(None)
        self.assertEqual(callback.call_args.args[0], [second, first, second])

    def test_browse_appends_and_cancel_does_not_apply_or_change_last_selection(self):
        original = self.folder('original')
        added = self.folder('added')
        frame, callback = self.selector(paths=[original])
        with patch.object(wx, 'DirDialog') as dialog:
            dialog.return_value.ShowModal.return_value = wx.ID_OK
            dialog.return_value.GetPath.return_value = added
            event = wx.CommandEvent(wx.wxEVT_BUTTON, frame.browse_button.GetId())
            event.SetEventObject(frame.browse_button)
            frame.browse_button.GetEventHandler().ProcessEvent(event)
            dialog.return_value.Destroy.assert_called_once()
        self.assertEqual(frame._paths(), [original, added])
        frame.on_cancel(None)
        callback.assert_not_called()

    def test_video_browse_supports_all_decoder_extensions_and_remembers_folder(self):
        frame, _ = self.selector(video=True)
        paths = [str(self.root / 'one.webm'), str(self.root / 'two.rmvb')]
        with patch.object(wx, 'FileDialog') as dialog:
            dialog.return_value.ShowModal.return_value = wx.ID_OK
            dialog.return_value.GetPaths.return_value = paths
            frame.on_browse(None)
            self.assertIn('*.webm', dialog.call_args.kwargs['wildcard'])
            self.assertIn('*.rmvb', dialog.call_args.kwargs['wildcard'])
            dialog.return_value.Destroy.assert_called_once()
        self.assertEqual(frame._paths(), paths)
        self.assertEqual(frame.picker_locations.initial('manual', 2, True), str(self.root))
        self.assertEqual(frame.GetTitle(), 'Parallel video sources')

    def test_rejected_selection_stays_editable_with_the_backend_error(self):
        for video in (False, True):
            with self.subTest(video=video):
                frame, callback = self.selector(video=video)
                paths = [str(self.root / 'missing')]
                frame.refresh_txt(paths)
                frame.on_apply(None)
                self.assertFalse(frame.IsEnabled())
                submitted, completed = callback.call_args.args
                self.assertEqual(submitted, paths)
                frame.on_cancel(None)
                completed(False, 'Source does not exist')
                self.assertTrue(frame.IsEnabled())
                self.assertIn('Source does not exist', frame.source_hint.GetLabel())
                with patch('mulimgviewer.desktop.ui.dialogs.source_selection.tr', side_effect=lambda key: 'Translated: ' + key):
                    frame._refresh_language()
                    self.assertEqual(frame.source_hint.GetLabel(), 'Translated: Source does not exist')
                self.assertEqual(frame._paths(), paths)

    def test_existing_repeated_video_sources_remain_separate_sources(self):
        paths = ['clip.mp4', 'clip.mp4']
        frame, callback = self.selector(video=True, paths=paths)
        self.assertEqual(frame._paths(), paths)
        self.assertEqual(frame.source_count.GetLabel(), '2 sources')
        frame.on_apply(None)
        self.assertEqual(callback.call_args.args[0], paths)

    def test_clear_shortcuts_preserve_standard_text_selection_and_undo(self):
        frame, _ = self.selector()
        self.assertIsNone(frame.GetMenuBar())
        keys = [(flags, key) for flags, key, _ in frame._selection_accelerators]
        self.assertNotIn((wx.ACCEL_CTRL, ord('A')), keys)
        self.assertNotIn((wx.ACCEL_CTRL, ord('Z')), keys)
        self.assertIn((wx.ACCEL_NORMAL, wx.WXK_ESCAPE), keys)
        event = wx.CommandEvent(wx.wxEVT_MENU, frame.cancel_button.GetId())
        event.SetEventObject(frame)
        frame.GetEventHandler().ProcessEvent(event)

    def test_apply_and_cancel_buttons_are_connected_in_fbp(self):
        for button_name in ('apply_button', 'cancel_button'):
            with self.subTest(button=button_name):
                frame, callback = self.selector()
                folder = self.folder(button_name)
                frame.refresh_txt([folder])
                button = getattr(frame, button_name)
                event = wx.CommandEvent(wx.wxEVT_BUTTON, button.GetId())
                event.SetEventObject(button)
                button.GetEventHandler().ProcessEvent(event)
                if button_name == 'apply_button':
                    self.assertEqual(callback.call_args.args[0], [folder])
                else:
                    callback.assert_not_called()

    def test_force_close_does_not_get_stuck_on_invalid_paths(self):
        frame, callback = self.selector()
        frame.refresh_txt([str(self.root / 'missing')])
        with patch.object(frame, 'Destroy', wraps=frame.Destroy) as destroy:
            frame.Close(force=True)
            destroy.assert_called_once()
        callback.assert_not_called()

    def test_native_close_cancels_the_pending_manual_selection(self):
        frame, callback = self.selector()
        frame.cancel_selection = Mock()
        cancelled = frame.cancel_selection
        frame.refresh_txt([self.folder('close')])
        frame.Close()
        callback.assert_not_called()
        cancelled.assert_called_once_with()

    def test_virtual_index_list_fetches_only_requested_row(self):
        frame = wx.Frame(None)
        self.windows.append(frame)
        control = VirtualIndexList(frame, style=wx.LC_REPORT | wx.LC_VIRTUAL)
        control.get_row = Mock(return_value=('source', 'frame'))
        self.assertEqual(control.OnGetItemText(123, 1), 'frame')
        control.get_row.assert_called_once_with(123)
        self.assertEqual(control.OnGetItemText(123, 9), '')

    def test_index_sizes_translated_headers_at_high_dpi_and_keeps_manual_width(self):
        from mulimgviewer.desktop.ui.dialogs.index_table import IndexTable
        from mulimgviewer.src.index_model import view_columns

        self.addCleanup(set_language, current_language())
        model = Mock(video=False, visual_total=0)
        model.rows.return_value = 0
        model.summary_fields.side_effect = lambda: dict(mode='Image', input='Sequential', pages=0, sources=0, items=0)
        frame = IndexTable(None, model, show=False)
        self.windows.append(frame)
        table = frame.index_table
        with patch.object(frame, 'FromDIP', side_effect=lambda size: size * 2):
            for view in (2, 0):
                frame._choose_view(view)
                frame.change_view(None)
                for n, column in enumerate(view_columns(view, False)):
                    label = table.GetColumn(n).GetText()
                    self.assertGreaterEqual(table.GetColumnWidth(n), column.width * 2, label)
                    self.assertGreater(table.GetColumnWidth(n), table.GetTextExtent(label).width, label)
            table.SetColumnWidth(0, 60)
            manual = table.GetColumnWidth(0)
            set_language('de')
            self.assertEqual(table.GetColumnWidth(0), manual)
            search = frame.m_search_txt
            self.assertGreater(search.GetMinSize().width, search.GetTextExtent(search.GetToolTipText()).width)


if __name__ == '__main__':
    unittest.main()
