"""Integration regressions for opt-in native video preview and source operations."""
import gc
import os
from pathlib import Path
import shutil
import tempfile
import threading
import unittest
from unittest.mock import patch

from PIL import Image
from mulimgviewer.browser.browser_controls import BrowserSession
from mulimgviewer.src.deferred_frames import DeferredFrames
from mulimgviewer.src.export_controller import ExportDecoder
from mulimgviewer.src.video_manager import VideoManager

SOURCE = Path(__file__).resolve().parents[1] / 'assets' / 'videos' / 'source_001.mp4'


def pixels(path):
    with Image.open(path) as image:
        return image.size, image.convert('RGBA').tobytes()


class DeferredFramesTests(unittest.TestCase):
    def open_video(self, enabled=True, source=SOURCE, **settings):
        view = BrowserSession()
        self.addCleanup(view.close)
        options = dict(video_mode=True, choice_input_mode=2, row_col='1,1', row_col_one_img='1,1',
                       img_resolution='16,8', show_scale='1,1', cache_frames='1', cache_multiplier='1',
                       title_show=False, show_magnifer=False, show_original=True,
                       video_defer_original_frames=enabled, cache_save_format=0)
        view.handle(dict(action='open', paths=[str(source)], settings={**options, **settings}))
        page = view.video_pipeline.published_page(0)
        self.assertIsNotNone(page, view.cfg.video_last_message)
        return view, page, Path(page.state['flist'][0])

    def test_admission_counts_retired_readers_and_falls_back_at_limit(self):
        store = DeferredFrames()
        image = Image.new('RGB', (80, 40))
        small = image.resize((16, 8))
        store.configure(1550)
        self.assertTrue(store.put('a', image, small, 0, 0, (1,)))
        self.assertFalse(store.put('b', image, small, 0, 1, (1,)))
        self.assertEqual(store.status(['a', 'b'], (1,)), (1, {'Preview memory limit'}))
        page = store.page(['a'], (1,), lambda key: None)
        store.prune(set())
        self.assertEqual(store.status(['a', 'b'], (1,)), (0, set()))
        self.assertGreater(store.bytes, 0)
        self.assertFalse(store.put('b', image, small, 0, 1, (1,)))
        self.assertIs(page.pixel(('preview', 'a', (16, 8), int(Image.BICUBIC))), small)
        del page
        gc.collect()
        self.assertEqual(store.bytes, 0)
        self.assertTrue(store.put('b', image, small, 0, 1, (2,)))
        store.retire_previews()
        self.assertEqual(store.status(['b'], (2,)), (0, {'Virtual / not cached'}))
        self.assertIsNone(store.get('b'))

    def test_selected_export_presentation_and_native_materialization_match(self):
        for fmt in (0, 1):
            results = []
            for enabled in (False, True):
                with self.subTest(format=fmt, deferred=enabled):
                    view, page, path = self.open_video(enabled, cache_save_format=fmt)
                    self.assertEqual(path.exists(), not enabled)
                    native = view.video_pipeline
                    bitmap = native.prepare_video_image(page.path, (), page.state['_rendered_canvas_size'])[0]
                    before = pixels(view.frame), bitmap.tobytes()
                    with tempfile.TemporaryDirectory() as out:
                        view.handle(dict(action='save', directory=out, output=2,
                                         settings=dict(save_format=1, output_scale='1,1')))
                        view.save_future.result(timeout=30)
                        exports = [pixels(f) for f in sorted(Path(out).rglob('*.png'))]
                        self.assertTrue(exports, view.save_status)
                    if enabled:
                        self.assertTrue(path.is_file())
                        native._pixel_cache.clear()
                        self.assertIsNone(native.request_original(path, view.raw_files[path]))
                    results.append((before, exports, pixels(path)))
                    view.commit_canvas_image_edit('rotate', 0, revision=view.revision)
                    self.assertEqual(pixels(path)[0], results[-1][-1][0][::-1])
            self.assertEqual(results[0], results[1])

    def save_selection(self, view, **settings):
        with tempfile.TemporaryDirectory() as out:
            view.handle(dict(action='save', directory=out, output=1,
                             settings=dict(save_format=1, output_scale='1,1', **settings)))
            view.save_future.result(timeout=30)
            files = list(Path(out).rglob('select_images/**/*.png'))
            self.assertEqual(len(files), 1, view.save_status)
            self.assertFalse(list(view.root.glob('mulimg-export-*')))
            return pixels(files[0])

    def test_session_batches_and_lazy_frames_with_empty_magnifier(self):
        view, _, path = self.open_video(cache_save_format=1, show_magnifer=True)
        batch = view.root / 'video-001'
        self.assertEqual(view.image_pipeline.cache_root, batch)
        self.assertEqual(path.parent, batch / 'sources' / SOURCE.stem / 'frames')
        self.assertTrue((path.parent.parent / 'source.json').is_file())
        self.assertFalse(path.parent.exists())
        self.save_selection(view)
        self.assertTrue(path.is_file())
        self.assertFalse(list(batch.glob('.work/task-*/source_*')))
        with tempfile.TemporaryDirectory() as directory:
            Image.new('RGB', (32, 24)).save(Path(directory) / 'a.png')
            view.handle(dict(action='open', paths=[directory],
                             settings=dict(video_mode=False, choice_input_mode=0)))
            self.assertEqual(view.image_pipeline.cache_root, view.root / 'image-002')
            for cleanup in view._batch_cleanups:
                cleanup.result(timeout=10)
            self.assertFalse(batch.exists())
            self.assertFalse(list(view.root.glob('image-002/sources/*/frames')))

    def test_repeat_pick_reuses_full_size_original_without_decoding(self):
        view, _, path = self.open_video(cache_save_format=1)
        self.assertFalse(path.exists())
        with patch.object(ExportDecoder, '_decode_range', side_effect=AssertionError('private decode')):
            first = self.save_selection(view)
            self.assertEqual(first[0], (64, 48))
            self.assertEqual(first, pixels(path))
            with patch.object(view.video_pipeline, '_save_frame', side_effect=AssertionError('duplicate decode')):
                self.assertEqual(first, self.save_selection(view))

    def test_auto_cache_jpeg_save_reuses_png_original_for_combined_output(self):
        view, _, path = self.open_video(cache_save_format=2, save_format=0)
        self.assertEqual(path.suffix, '.png')
        self.assertFalse(path.exists())
        with tempfile.TemporaryDirectory() as out, patch.object(
                ExportDecoder, '_decode_range', side_effect=AssertionError('unexpected private decode')):
            for _ in range(2):
                view.handle(dict(action='save', directory=out, output=6,
                                 settings=dict(save_format=0, output_scale='1,1')))
                view.save_future.result(timeout=30)
                self.assertEqual(view.save_status, 'Save: success')
                self.assertTrue(path.is_file())
                selected = list(Path(out).rglob('select_images/**/*.jpg'))
                self.assertEqual(len(selected), 1)
                with Image.open(selected[0]) as image:
                    self.assertEqual((image.format, image.size), ('JPEG', (64, 48)))
                    image.load()
                self.assertFalse(list(view.root.glob('mulimg-export-*')))

    def test_lossless_pick_does_not_fill_a_jpeg_cache(self):
        view, _, path = self.open_video(cache_save_format=0)
        with patch.object(view.video_pipeline, '_save_frame', side_effect=AssertionError('wrong format')):
            saved = self.save_selection(view, cache_save_format=1)
        self.assertEqual(saved[0], (64, 48))
        self.assertFalse(path.exists())
        self.assertFalse(list(path.parent.glob('*.png')))

    def test_pick_falls_back_when_original_cannot_be_written(self):
        view, _, path = self.open_video(cache_save_format=1)
        with patch.object(view.video_pipeline, '_save_frame', side_effect=OSError('cache unavailable')):
            saved = self.save_selection(view)
        self.assertEqual(saved[0], (64, 48))
        self.assertFalse(path.exists())
        self.assertEqual(saved, self.save_selection(view))
        self.assertTrue(path.is_file())

    def test_bulk_pick_does_not_extend_playback_window(self):
        view, _, path = self.open_video(cache_save_format=1)
        vm = view.video_pipeline
        with tempfile.TemporaryDirectory() as out:
            view.handle(dict(action='save', directory=out, output=1,
                             settings=dict(save_format=1, output_scale='1,1', auto_save_all=True)))
            view.save_future.result(timeout=30)
            files = list(Path(out).rglob('select_images/**/*.png'))
            self.assertEqual(len(files), view.cfg.video_num_list[0], view.save_status)
        first, stop = vm._raw_windows[0]
        self.assertLess(stop, len(files))
        allowed = {vm._filename_converter(i, 0, view.cfg) for i in range(first, stop)}
        self.assertTrue(path.is_file())
        self.assertLessEqual({p.name for p in path.parent.glob('*.png')}, allowed)

    def test_concurrent_original_requests_share_one_job(self):
        view, _, path = self.open_video(cache_save_format=1)
        vm = view.video_pipeline
        entered, release = threading.Event(), threading.Event()
        save = vm._save_frame

        requests = []

        def pending(*args, **kwargs):
            # The playback scheduler can also prefetch the next preview.
            if getattr(kwargs.get('config'), '_require_original', False):
                requests.append(args[1:4])
                entered.set()
                release.wait(5)
            return save(*args, **kwargs)

        with patch.object(vm, '_save_frame', side_effect=pending):
            try:
                first = vm.request_original(path, view.raw_files[path])
                self.assertTrue(entered.wait(2))
                self.assertIs(first, vm.request_original(path, view.raw_files[path]))
            finally:
                release.set()
            first.result(timeout=15)
            self.assertEqual(requests, [(0, 0, 0)])
        self.assertTrue(path.is_file())

    def test_automatic_size_and_filename_titles_match_immediate_cache_and_export(self):
        settings = dict(title_show=True, title_auto=False, title_show_parent=True, title_show_suffix=True,
                        title_show_name=True, title_font_size='8', cache_save_format=1,
                        img_resolution='-1,-1', show_scale='0.5,0.5')
        results = []
        for enabled in (False, True):
            view, page, path = self.open_video(enabled, **settings)
            self.assertEqual(path.exists(), not enabled)
            self.assertEqual(tuple(page.state['img_resolution_show']), (32, 24))
            labels = [''.join(layer['lines']) for layer in page.state['pdf_title_layers']]
            self.assertTrue(any(path.name in label for label in labels), labels)
            if enabled:
                self.assertIn('Deferred originals: 1/1', view.performance_tooltip(str))
            with tempfile.TemporaryDirectory() as out:
                view.handle(dict(action='save', directory=out, output=2,
                                 settings=dict(save_format=1, output_scale='1,1')))
                view.save_future.result(timeout=30)
                exports = [pixels(f) for f in sorted(Path(out).rglob('*.png'))]
                self.assertTrue(exports, view.save_status)
            if enabled:
                self.assertTrue(path.is_file())
                self.assertIn('Deferred originals: 0/1', view.performance_tooltip(str))
            results.append((labels, pixels(view.frame), exports, pixels(path)))
        self.assertEqual(results[0], results[1])

    def test_automatic_preview_rechecks_geometry_before_composing(self):
        settings = dict(img_resolution='-1,24', show_scale='0.5,0.5', cache_save_format=1)
        baseline, _, _ = self.open_video(False, **settings)
        # Simulate a forecast based on metadata that omitted a rotation.
        with patch.object(VideoManager, '_preview_resize_target', return_value=(12, 16)):
            view, page, path = self.open_video(**settings)
        self.assertTrue(path.is_file())
        self.assertEqual(tuple(page.state['img_resolution_show']), (16, 12))
        self.assertEqual(pixels(view.frame), pixels(baseline.frame))

    def test_original_and_preview_share_the_same_budget(self):
        store = DeferredFrames()
        image = Image.new('RGB', (80, 40))
        small = image.resize((16, 8))
        store.configure(1024 + 2 + 4 * 80 * 40)
        self.assertTrue(store.put('a', image, None, 0, 0, (1,)))
        self.assertEqual(store.bytes, store.limit)
        self.assertFalse(store.put('b', image, small, 1, 0, (1,)))
        self.assertIs(store.page(['a'], (1,), lambda key: None).pixel('a'), image)
        store.discard('a')
        self.assertTrue(store.put('b', image, small, 1, 0, (1,)))
        self.assertIsNone(store.get('b').original)
        self.assertFalse(store.put('a', image, None, 0, 0, (1,)))

    def test_deferred_layouts_match_png_and_materialize_only_on_request(self):
        for size, mode in (('-1,-1', 0), ('48,36', 0), ('96,72', 0), ('32,24', 1)):
            with self.subTest(size=size, mode=mode):
                settings = dict(img_resolution=size, choice_normalized_size=mode, cache_save_format=1)
                baseline, _, reference = self.open_video(False, **settings)
                view, _, path = self.open_video(**settings)
                self.assertFalse(path.exists())
                self.assertIn('Deferred originals: 1/1', view.performance_tooltip(str))
                self.assertEqual(pixels(view.frame), pixels(baseline.frame))
                vm = view.video_pipeline
                full_size = size != '48,36'
                self.assertEqual(vm._deferred.get(path).original is not None, full_size)
                if full_size:
                    with patch.object(vm, '_save_frame', side_effect=AssertionError('decoded twice')):
                        vm.request_original(path).result(timeout=10)
                else:
                    vm.request_original(path).result(timeout=10)
                self.assertEqual(pixels(path), pixels(reference))

    def test_magnifier_only_uses_full_pixels_without_a_file(self):
        results = []
        for enabled in (False, True):
            view, _, path = self.open_video(enabled, img_resolution='-1,-1', cache_save_format=1)
            view.handle(dict(action='box', revision=view.revision, points=[3, 3, 18, 18]))
            view.handle(dict(action='refresh', settings=dict(show_original=False, show_magnifer=True,
                                                           magnifier_show_scale='1,1', zoom_match_aspect=False)))
            self.assertTrue(view.boxes)
            self.assertFalse(view.manager.layout_params[16])
            self.assertLess(pixels(view.frame)[0][0], 64)
            self.assertEqual(path.exists(), not enabled)
            if enabled:
                self.assertIsNotNone(view.video_pipeline._deferred.get(path).original)
            results.append(pixels(view.frame))
        self.assertEqual(*results)

    def test_metadata_algorithms_and_toggle_restore_full_frames(self):
        for settings in (dict(title_show=True, title_exif=True),
                         dict(title_show=True, title_show_rename=True),
                         dict(title_show=False, show_custom_func=True),
                         dict(show_custom_func=False, video_defer_original_frames=False)):
            view, page, path = self.open_video()
            self.assertFalse(path.exists())
            view.handle(dict(action='refresh', settings=settings))
            self.assertTrue(path.is_file(), settings)
            self.assertIsNotNone(view.video_pipeline.published_page(0), view.cfg.video_last_message)
            if settings.get('title_exif'):
                self.assertIn('Deferred originals: 0/1 · EXIF', view.performance_tooltip(str))

    def test_low_limit_retires_active_records_and_rebuilds_window(self):
        view, page, path = self.open_video()
        video = view.video_pipeline
        self.assertFalse(path.exists())
        old_token = video._window_token
        view.cfg.memory_budget = 16384
        video._configure_video_memory()
        self.assertNotEqual(old_token, video._window_token)
        view.render(layout_ready=True)
        self.assertTrue(path.is_file())
        self.assertIsNotNone(video.published_page(0))

    def test_export_decodes_gaps_without_replacing_edited_frames(self):
        view, _, _ = self.open_video()
        cached = lambda index, video, path: index in (1, 3)
        decoder = ExportDecoder(lambda: False, cached)
        self.addCleanup(decoder.close)
        with patch.object(decoder, '_decode_range') as decode:
            decoder._save_frame_impl(str(SOURCE), 0, 5, 0, view.cfg)
            self.assertEqual([(call.args[1], call.args[2]) for call in decode.call_args_list],
                             [(0, 0), (2, 2), (4, 5)])

    def test_changed_source_cannot_be_used_to_materialize_a_previous_frame(self):
        folder = tempfile.TemporaryDirectory()
        self.addCleanup(folder.cleanup)
        source = Path(shutil.copyfile(SOURCE, Path(folder.name) / SOURCE.name))
        view, _, path = self.open_video(source=source)
        stamp = source.stat()
        os.utime(source, ns=(stamp.st_atime_ns, stamp.st_mtime_ns + 10**9))
        with self.assertRaisesRegex(ValueError, 'Video file changed'):
            view.video_pipeline.request_original(path, view.raw_files[path]).result(timeout=15)
        self.assertFalse(path.exists())

    def test_stale_async_edit_keeps_source_untouched_and_reports_failure(self):
        view, _, path = self.open_video()
        view.asynchronous = True
        video = view.video_pipeline
        entered, release = threading.Event(), threading.Event()
        save = video._save_frame
        def pending(*args, **kwargs):
            entered.set()
            release.wait(5)
            return save(*args, **kwargs)
        with patch.object(video, '_save_frame', pending):
            try:
                view.commit_canvas_image_edit('rotate', 0, revision=view.revision)
                self.assertTrue(entered.wait(2))
                self.assertFalse(view._canvas_edit_completion.done())
                view.revision += 1
            finally:
                release.set()
            with self.assertRaisesRegex(ValueError, 'page changed'):
                view._canvas_edit_completion.result(timeout=5)
        self.assertEqual(pixels(path)[0], (64, 48))
