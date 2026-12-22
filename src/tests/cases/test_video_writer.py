"""Fault injection for memory-first video publication and file consumers."""
import errno
import json
import os
import shutil
import tempfile
import threading
import unittest
from concurrent.futures import CancelledError
from pathlib import Path
from time import monotonic
from types import SimpleNamespace
from unittest.mock import Mock, patch

from PIL import Image

from mulimgviewer.browser.browser_controls import BrowserSession
from mulimgviewer.src.cache_layout import page_catalog_path
from mulimgviewer.src.playback_policy import AdaptiveAdmissionBudget
from mulimgviewer.src.video_manager import VideoManager
from mulimgviewer.src.video_writer import CacheWriter, FileLocks


SOURCE = Path(__file__).resolve().parents[1] / 'assets' / 'videos' / 'source_001.mp4'
OPTIONS = dict(video_mode=True, choice_input_mode=2, row_col='1,1', row_col_one_img='1,1',
               title_show=False, show_magnifer=False, show_scale='1,1', img_resolution='32,24',
               cache_frames='1', cache_multiplier='1', video_defer_original_frames=False,
               cache_save_format=1)


class VideoWriterTests(unittest.TestCase):
    def session(self):
        session = BrowserSession(asynchronous=True)
        self.addCleanup(session.close)
        session.memory_frames = True
        return session

    def wait_for(self, session, predicate):
        deadline = monotonic() + 10
        while monotonic() < deadline:
            session.video_notice.clear()
            result = predicate()
            if result:
                return result
            session.video_notice.wait(.02)
        self.fail(f'No publication: {session.cfg.video_last_message} {session.video_pipeline.cache_write_error}')

    def test_capacity_includes_running_jobs_and_releases_after_cancellation(self):
        writer = CacheWriter('test-slow-disk', 1, 2)
        writer.configure(100)
        gate = threading.Event()
        try:
            first = writer.submit(60, lambda: gate.wait(5))
            self.assertIsNone(writer.submit(41, lambda: None))
            queued = writer.submit(40, lambda: None)
            self.assertIsNone(writer.submit(1, lambda: None))
            self.assertTrue(queued.cancel())
            self.assertEqual((writer.pending, writer.bytes), (1, 60))
            self.assertFalse(writer.drain(.01))
            gate.set()
            self.assertTrue(first.result(timeout=2))
            self.assertTrue(writer.drain(2))
            self.assertEqual((writer.pending, writer.bytes, writer.peak_bytes), (0, 0, 100))
        finally:
            gate.set()
            writer.shutdown()
        with self.assertRaises(CancelledError):
            writer.submit(1, lambda: None)

    def test_resize_preserves_inflight_files_and_never_reopens_a_closed_writer(self):
        writer = CacheWriter('test-resize', 1, 2)
        writer.configure(100)
        gate = threading.Event()
        try:
            original = writer.pool
            first = writer.submit(60, lambda: gate.wait(5))
            second = writer.submit(40, lambda: 42)
            self.assertEqual(writer.resize_if_idle(2), 1)
            self.assertIs(writer.pool, original)
            self.assertEqual((writer.pending, writer.bytes), (2, 100))
            gate.set()
            self.assertTrue(first.result(timeout=2))
            self.assertEqual(second.result(timeout=2), 42)
            self.assertTrue(writer.drain(2))
            self.assertEqual(writer.resize_if_idle(2), 2)
            self.assertIsNot(writer.pool, original)
            self.assertIsNone(writer.submit(101, lambda: None))
            self.assertEqual(writer.submit(100, lambda: 7).result(timeout=2), 7)
            self.assertTrue(writer.drain(2))
            self.assertEqual((writer.completed, writer.bytes), (3, 0))
        finally:
            gate.set()
            writer.shutdown()
        self.assertEqual(writer.resize_if_idle(1), 2)
        with self.assertRaises(CancelledError):
            writer.submit(1, lambda: None)

    def test_large_png_queue_tracks_sources_memory_and_cpu(self):
        paths = ['a', 'b', 'c', 'd']
        cfg = SimpleNamespace(video_mode=True, power_mode=3, parallel_to_sequential=False,
                              real_video_path=paths, cache_save_format=1, thread=16,
                              memory_budget=8 * 1024**3, video_defer_original_frames=False)
        vm = VideoManager.__new__(VideoManager)
        vm.shared_config = cfg
        vm._raw_writer = CacheWriter('test-large', 4, 64)
        self.addCleanup(vm._raw_writer.shutdown)
        vm._decoder_bank = SimpleNamespace(available=True)
        vm._video_dimensions = dict.fromkeys(paths, (4096, 2304))
        base = vm._base_raw_limit = 256 * 1024**2
        vm._supports_raw_handoff = Mock(return_value=True)
        limit = vm._raw_queue_limit()
        self.assertGreaterEqual(limit, 4 * (15 * 4096 * 2304 + 65536))
        self.assertLessEqual(limit, 900 * 1024**2)
        vm._raw_writer.configure(limit)
        self.assertEqual(vm._decode_plan('a', cfg, 3, 6).codec_threads, 2)
        with patch.object(cfg, 'memory_budget', 3 * 1024**3):
            self.assertLessEqual(vm._raw_queue_limit(), int(cfg.memory_budget * .12))
        for key, value in [('real_video_path', ['a']), ('thread', 4), ('power_mode', 2),
                           ('parallel_to_sequential', True), ('video_defer_original_frames', True),
                           ('cache_save_format', 0), ('memory_budget', 1024**3)]:
            with self.subTest(key=key), patch.object(cfg, key, value):
                self.assertEqual(vm._raw_queue_limit(), base)
        vm._raw_writer.configure(base)
        self.assertEqual(vm._decode_plan('a', cfg, 3, 6).codec_threads, 1)
        vm._video_dimensions = dict.fromkeys(paths, (1920, 1080))
        self.assertEqual(vm._raw_queue_limit(), base)

    def test_dense_png_reserves_cpu_only_for_affordable_raw_encoders(self):
        paths = [str(i) for i in range(24)]
        cfg = SimpleNamespace(video_mode=True, power_mode=3, parallel_to_sequential=False,
                              real_video_path=paths, count_per_action=1, cache_save_format=1,
                              video_defer_original_frames=False, thread=16, cache_num=2, cache_multiplier=3)
        vm = VideoManager.__new__(VideoManager)
        vm.shared_config = cfg
        vm._raw_writer = CacheWriter('test-budget', 4, 64)
        self.addCleanup(vm._raw_writer.shutdown)
        vm._video_dimensions = dict.fromkeys(paths, (1280, 720))
        vm._video_dimensions['0'] = (1080, 1080)
        vm._decoder_bank = SimpleNamespace(available=True)
        consumer = SimpleNamespace(frame_output='file')
        vm._ui = lambda: consumer
        vm._window_token = None
        vm._supports_raw_handoff = Mock(return_value=True)
        self.assertFalse(vm._can_queue_raw(cfg, None, 1080 * 1080))
        vm._playback_video_indices = lambda: (range(len(paths)), 100)
        vm._pacing_context = lambda: 'dense'
        vm._extract_threads, vm._stitch_threads = 12, 4
        vm._admission_optimizer = AdaptiveAdmissionBudget()
        frame = 15 * 1080 * 1080 + 65536
        for capacity, workers, limit in [(8, 8, 8), (6, 6, 10), (2, 4, 16)]:
            vm._raw_writer.configure(capacity * frame)
            self.assertEqual(vm._admission_limit(), limit)
            self.assertEqual(vm._raw_writer.workers, workers)
            self.assertEqual(vm._admission_optimizer.ceiling, limit)
        vm._raw_writer.configure(10 * frame)
        with patch.object(consumer, 'frame_output', 'pixels'):
            with patch('mulimgviewer.src.video_manager.isal_zlib', None):
                self.assertEqual(vm._admission_limit(), 16)
            with patch('mulimgviewer.src.video_manager.isal_zlib', object()):
                self.assertEqual(vm._admission_limit(), 8)
                with patch.object(cfg, 'cache_png_compression_level', 6, create=True):
                    self.assertEqual(vm._admission_limit(), 16)
        for key, value in [('video_defer_original_frames', True), ('parallel_to_sequential', True),
                           ('cache_save_format', 0), ('power_mode', 2), ('count_per_action', 2)]:
            with self.subTest(key=key), patch.object(cfg, key, value):
                self.assertEqual(vm._admission_limit(), 16)
                self.assertEqual(vm._raw_writer.workers, 4)
        self.assertEqual(vm._raw_writer_budget(range(4), 16), 4)
        with patch.dict(vm._video_dimensions, {'0': (0, 0)}):
            self.assertEqual(vm._admission_limit(), 16)
        vm._supports_raw_handoff.return_value = False
        self.assertEqual(vm._admission_limit(), 16)

        # Once the previous writes have drained a new split takes effect
        # without waiting for the optimizer to finish its first trial.
        cfg.is_playing, cfg.manual_interval = True, None
        vm._supports_raw_handoff.return_value = True
        vm._pipeline_workers = SimpleNamespace(total_budget=16)
        vm._cache_guard = threading.RLock()
        vm._produced_pages = 1
        vm._compute_buffer_depth = lambda: 0
        vm._initialize_thread_pools = Mock()
        vm._maybe_tune_admission()
        vm._initialize_thread_pools.assert_called_once_with()
        self.assertEqual(vm._raw_writer.workers, 8)
        vm._pipeline_workers.total_budget = 8
        vm._maybe_tune_admission()
        vm._initialize_thread_pools.assert_called_once_with()

    def test_file_lock_excludes_directory_operations_and_rolls_back_partial_acquisition(self):
        locks = FileLocks()
        checked = []

        def probe():
            for lock in (locks.entry(2), locks.entry(3), locks):
                acquired = lock.acquire(blocking=False)
                checked.append(acquired)
                if acquired:
                    lock.release()

        with locks.entry(3):
            worker = threading.Thread(target=probe)
            worker.start()
            worker.join(2)
            self.assertEqual(checked, [True, False, False])
            self.assertTrue(locks.entry(2).acquire(blocking=False))
            locks.entry(2).release()
        with locks:
            worker = threading.Thread(target=probe)
            worker.start()
            worker.join(2)
            self.assertEqual(checked[3:], [False, False, False])

    def test_pending_original_is_readable_but_file_consumers_wait_for_commit(self):
        session = self.session()
        entered, release = threading.Event(), threading.Event()
        commit = VideoManager._commit_raw
        originals = []

        def delayed(manager, index, image, *args):
            if index == 0:
                originals.append(image.copy())
                entered.set()
                if not release.wait(10):
                    raise TimeoutError('Original was never released')
            return commit(manager, index, image, *args)

        with patch.object(VideoManager, '_commit_raw', delayed):
            try:
                session.load([str(SOURCE)], OPTIONS)
                vm = session.video_pipeline
                self.assertTrue(entered.wait(5))
                page = self.wait_for(session, lambda: session.ready_frame(0))
                path = Path(page.state['flist'][0])
                self.assertFalse(path.exists())
                future = vm.request_original(str(path))
                self.assertFalse(future.done())
                self.assertEqual(vm._list_missing_range(0, 0, 0), [])
                self.assertIsNotNone(session.collect_frame())
            finally:
                release.set()
            self.assertTrue(future.result(timeout=5))
            with Image.open(path) as saved:
                self.assertEqual(saved.tobytes(), originals[0].tobytes())
            self.assertEqual(len(originals), 1)

    def test_late_lossless_original_does_not_evict_full_size_display(self):
        session = self.session()
        release = threading.Event()
        commit = VideoManager._commit_raw

        def delayed(manager, *args):
            if not release.wait(10):
                raise TimeoutError('Original not released')
            return commit(manager, *args)

        with patch.object(VideoManager, '_commit_raw', delayed):
            try:
                session.load([str(SOURCE)], dict(OPTIONS, img_resolution='-1,-1',
                                                 gap='0,0,0,0,0,0,0,0,0,0'))
                vm = session.video_pipeline
                self.wait_for(session, lambda: vm._cached_batch_path(0))
                page = vm.published_page(0)
                path = Path(page.state['flist'][0])
                self.assertFalse(path.exists())
                pixels = page.pixels
                vm._pixel_cache.configure(4 * pixels.width * pixels.height)
                self.assertIs(vm.published_page(0).pixels, pixels)
            finally:
                release.set()
            self.assertTrue(vm._raw_writer.drain(5))
            self.assertIs(vm.published_page(0).pixels, pixels)
            with Image.open(path) as saved:
                self.assertEqual(saved.size, pixels.size)
                saved.verify()

    def test_slow_rename_does_not_block_the_next_decoded_page(self):
        session = self.session()
        entered, release = threading.Event(), threading.Event()
        replace = os.replace
        blocked = []

        def delayed(source, destination, *args, **kwargs):
            if Path(source).name.startswith('__tmp_native_') and not entered.is_set():
                blocked.append(Path(destination))
                entered.set()
                if not release.wait(12):
                    raise TimeoutError('Raw rename not released')
            return replace(source, destination, *args, **kwargs)

        with patch.object(os, 'replace', delayed):
            try:
                session.load([str(SOURCE)], OPTIONS)
                self.assertTrue(entered.wait(5))
                self.wait_for(session, session.collect_frame)
                session.acknowledge_display(session.revision)
                self.assertTrue(session.advance(1))
                if session.waiting_for_page:
                    self.wait_for(session, session.collect_frame)
                self.assertEqual(session.presented_batch, 1)
                path = Path(session.manager.flist[0])
                self.assertNotEqual(blocked[0], path)
                if session.video_pipeline._raw_writer.pool._max_workers > 1:
                    self.wait_for(session, path.is_file)
                self.assertFalse(blocked[0].exists())
            finally:
                release.set()
        self.assertTrue(session.video_pipeline._raw_writer.drain(5))
        self.assertTrue(path.is_file())

    def test_title_matches_file_render_even_when_original_has_no_file_yet(self):
        options = dict(OPTIONS, title_show=True, title_show_name=True, title_show_parent=True,
                       title_show_suffix=True, img_resolution='320,180')
        reference = BrowserSession()
        self.addCleanup(reference.close)
        reference.load([str(SOURCE)], options)
        with Image.open(reference.frame) as image:
            expected = image.convert('RGBA')
        self.assertGreater(expected.height, 180)
        session = self.session()
        release = threading.Event()
        commit = VideoManager._commit_raw

        def delayed(manager, *args):
            if not release.wait(10):
                raise TimeoutError('Original not released')
            return commit(manager, *args)

        with patch.object(VideoManager, '_commit_raw', delayed):
            try:
                session.load([str(SOURCE)], options)
                page = self.wait_for(session, lambda: session.ready_frame(0))
                self.assertFalse(Path(page.state['flist'][0]).exists())
                self.assertEqual(page.state['_rendered_canvas_size'], expected.size)
                pixels = session.video_pipeline._pixel_cache.get(page.path) if page.path else page.pixels
                self.assertEqual(pixels.convert('RGBA').tobytes(), expected.tobytes())
            finally:
                release.set()

    def test_retry_enospc_sharing_violation_and_directory_failure(self):
        def make_commit(attempts, code, commit):
            def fail_twice(manager, page, config, canvas):
                if not page.batch:
                    attempts.append(page)
                    if len(attempts) < 3:
                        raise OSError(code, 'injected cache fault')
                return commit(manager, page, config, canvas)
            return fail_twice

        for code in (errno.ENOSPC, errno.EACCES, errno.ENOTDIR):
            with self.subTest(code=code):
                session = self.session()
                attempts = []
                commit = VideoManager._commit_page

                with patch.object(VideoManager, '_commit_page', make_commit(attempts, code, commit)):
                    session.load([str(SOURCE)], OPTIONS)
                    vm = session.video_pipeline
                    path = Path(self.wait_for(session, lambda vm=vm: vm._cached_batch_path(0)))
                    self.assertEqual(len(attempts), 3)
                    self.assertIs(attempts[0], attempts[-1])
                    self.assertEqual(vm._produced_pages, 1)
                    self.assertEqual(vm._committed_pages, 1)
                    self.assertFalse(vm.cache_write_error)
                    self.assertEqual(path.read_bytes(), attempts[0].encoding.get_bytes())
                    catalog = json.loads(page_catalog_path(path).read_text(encoding='utf8'))
                    self.assertEqual(Path(catalog['frame']), path.absolute())
                    self.assertEqual(catalog['page'], 1)
                    self.assertFalse(list(vm.disk_cache_dir.glob('__tmp*')))
                session.close()

    def test_persistent_page_failure_is_visible_and_repair_does_not_count_twice(self):
        session = self.session()
        with patch.object(VideoManager, '_commit_page', side_effect=OSError(errno.ENOSPC, 'disk full')):
            session.load([str(SOURCE)], OPTIONS)
            vm = session.video_pipeline
            self.wait_for(session, lambda: vm.cache_error_for(0))
            self.wait_for(session, lambda: not vm._window_stitches)
            self.assertTrue(vm._page_writer.drain(5))
            self.assertEqual(vm._page_writer.failed, 1)
            self.assertEqual(vm._page_writer.cancelled, 0)
            page = session.ready_frame(0)
            self.assertIsNone(page.path)
            self.assertIsNone(vm._cached_batch_path(0))
            self.assertEqual(vm._committed_pages, 0)
        session.request_frame_async(0)
        path = self.wait_for(session, lambda: vm._cached_batch_path(0))
        self.assertTrue(vm._page_writer.drain(5))
        self.assertFalse(vm.cache_error_for(0))
        self.assertEqual(vm._committed_pages, 1)
        self.assertEqual(vm._produced_pages, 1)
        with Image.open(path) as saved:
            self.assertEqual(saved.tobytes(), page.pixels.tobytes())
        vm._cache_failure(vm._window_token, 500, OSError('retired page'))
        vm._cache_failure(vm._window_token, (0, 500), OSError('retired raw'))
        self.assertFalse(vm.cache_write_error)

    def test_retired_page_cannot_overwrite_a_new_layout(self):
        session = self.session()
        entered, release = threading.Event(), threading.Event()
        commit = VideoManager._commit_page

        def delayed(manager, page, config, canvas):
            if not entered.is_set():
                entered.set()
                if not release.wait(10):
                    raise TimeoutError('Old version not released')
            return commit(manager, page, config, canvas)

        with patch.object(VideoManager, '_commit_page', delayed), \
                patch('mulimgviewer.src.video_manager.os.cpu_count', return_value=4):
            try:
                session.load([str(SOURCE)], OPTIONS)
                vm = session.video_pipeline
                self.assertTrue(entered.wait(5))
                old = session.ready_frame(0)
                self.assertIsNone(old.path)
                session.refresh_settings(dict(session.options, img_resolution='48,32'), page=1)
                session.request_frame_async(0)
                self.wait_for(session, lambda: vm._cached_batch_path(0))
                new = session.ready_frame(0)
                self.assertNotEqual(new.token, old.token)
                self.assertNotEqual(new.state['_rendered_canvas_size'], old.state['_rendered_canvas_size'])
            finally:
                release.set()
            self.assertTrue(vm._page_writer.drain(5))
            with Image.open(new.path) as saved:
                self.assertEqual(saved.size, new.state['_rendered_canvas_size'])
            self.assertFalse(list(vm.disk_cache_dir.glob('__tmp*')))
            self.assertFalse(vm.cache_write_error)

    def test_raw_failure_before_mosaic_is_reported_and_retry_repairs_the_file(self):
        session = self.session()
        entered, release = threading.Event(), threading.Event()
        stitch = VideoManager._run_window_stitch_leased_steps

        def late_reader(manager, *args, **kwargs):
            entered.set()
            if not release.wait(10):
                raise TimeoutError('Mosaic reader not released')
            return (yield from stitch(manager, *args, **kwargs))

        with patch.object(VideoManager, '_run_window_stitch_leased_steps', late_reader), \
                patch.object(VideoManager, '_commit_raw', side_effect=OSError(errno.ENOSPC, 'disk full')):
            try:
                session.load([str(SOURCE)], OPTIONS)
                vm = session.video_pipeline
                self.assertTrue(entered.wait(5))
                self.assertTrue(vm._raw_writer.drain(5))
                self.assertIn('disk full', vm.cache_error_for(0))
                self.assertNotIn((0, 0), vm._raw_ready_batches)
                self.assertIsNone(vm._cached_batch_path(0))
                with self.assertRaisesRegex(ValueError, 'disk full'):
                    session.collect_frame()
            finally:
                release.set()
        self.wait_for(session, lambda: not vm._window_stitches)
        session.request_frame_async(0)
        self.wait_for(session, lambda: vm._cached_batch_path(0))
        self.assertTrue(vm._raw_writer.drain(5))
        self.assertFalse(vm.cache_error_for(0))
        self.assertEqual(vm._list_missing_range(0, 0, 0), [])

    def test_first_step_before_refill_keeps_the_previous_page_writer(self):
        session = self.session()
        entered, release = threading.Event(), threading.Event()
        commit = VideoManager._commit_page

        def delayed(manager, page, config, canvas):
            if page.batch == 0:
                entered.set()
                if not release.wait(10):
                    raise TimeoutError('First page not released')
            return commit(manager, page, config, canvas)

        with patch.object(VideoManager, '_commit_page', delayed), \
                patch('mulimgviewer.src.video_manager.os.cpu_count', return_value=4):
            try:
                session.load([str(SOURCE)], OPTIONS)
                self.assertTrue(entered.wait(5))
                vm = session.video_pipeline
                self.assertIsNotNone(session.collect_frame())
                with patch.object(vm, 'update_cache'):
                    session.acknowledge_display(session.revision)
                self.assertTrue(session.advance(1))
                self.wait_for(session, lambda: vm._cached_batch_path(1))
                self.assertIn(0, vm._pending_pages)
            finally:
                release.set()
            self.assertTrue(vm._page_writer.drain(5))
            self.assertIsNotNone(vm._cached_batch_path(0))

    def test_seek_retires_inflight_file_and_source_switch_drains_its_own_writer(self):
        with tempfile.TemporaryDirectory() as directory:
            other = Path(directory) / 'other.mp4'
            shutil.copyfile(SOURCE, other)
            session = self.session()
            entered, release = threading.Event(), threading.Event()
            commit = VideoManager._commit_page

            def delayed(manager, page, config, canvas):
                if not entered.is_set():
                    entered.set()
                    if not release.wait(10):
                        raise TimeoutError('First page was never released')
                return commit(manager, page, config, canvas)

            with patch.object(VideoManager, '_commit_page', delayed), \
                    patch('mulimgviewer.src.video_manager.os.cpu_count', return_value=4):
                try:
                    session.load([str(SOURCE)], OPTIONS)
                    self.assertTrue(entered.wait(5))
                    vm = session.video_pipeline
                    session.request_frame_async(5)
                    self.wait_for(session, lambda: vm._cached_batch_path(5))
                    self.assertIsNone(vm._cached_batch_path(0))
                    self.assertNotIn(0, vm._pending_pages)
                finally:
                    release.set()
                self.assertTrue(vm._page_writer.drain(5))
                self.assertIsNone(vm._cached_batch_path(0))
                # The second scenario needs a new write. Revisiting an old
                # page can reuse its memory frame or a prefetched disk page.
                session.close()
                session = self.session()
                entered.clear()
                release.clear()
                try:
                    session.load([str(SOURCE)], OPTIONS)
                    vm = session.video_pipeline
                    self.assertTrue(entered.wait(5))
                    # A new source may reuse the same cache paths. Simulate
                    # the operating system completing I/O during retirement.
                    retire = vm._retire_writes
                    def retire_and_release():
                        retire()
                        release.set()
                    with patch.object(vm, '_retire_writes', retire_and_release):
                        session.load([str(other)], OPTIONS)
                finally:
                    release.set()
                self.assertTrue(vm._closed)
                self.assertTrue(vm._page_writer.drain(5))
                self.assertTrue(vm._raw_writer.drain(5))
                new = session.video_pipeline
                self.assertIsNot(new, vm)
                self.wait_for(session, lambda: new._cached_batch_path(0))
                current = session.ready_frame(0)
                self.assertEqual(Path(current.state['_status_video_paths'][0]), other)
                self.assertFalse(new.cache_write_error)
                session.close()

    def test_close_cancels_inflight_publication_and_joins_writer(self):
        session = self.session()
        entered, release = threading.Event(), threading.Event()
        commit = VideoManager._commit_page

        def delayed(manager, page, config, canvas):
            entered.set()
            if not release.wait(10):
                raise TimeoutError('Writer not released')
            return commit(manager, page, config, canvas)

        with patch.object(VideoManager, '_commit_page', delayed):
            try:
                session.load([str(SOURCE)], OPTIONS)
                vm = session.video_pipeline
                self.assertTrue(entered.wait(5))
                cleanup = session.close(wait=False)
                self.assertIsNone(vm.published_page(0))
            finally:
                release.set()
            if cleanup is not None:
                cleanup.result(timeout=10)
            for writer in (vm._page_writer, vm._raw_writer):
                self.assertTrue(writer.drain(5))
                self.assertEqual(writer.bytes, 0)
            self.assertEqual(vm._committed_pages, 0)
