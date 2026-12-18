"""Resource constraints and real asynchronous image-cache lifecycle regressions."""
import os
import queue
import sys
import tempfile
import threading
import time
import unittest
from pathlib import Path
from unittest.mock import patch

from PIL import Image

sys.path.insert(0, str(Path(__file__).resolve().parents[3] / 'src'))
from mulimgviewer.src.image_pipeline import ImagePipeline
from mulimgviewer.src.resources import resource_budget, cache_window, composition_workers, positive_cache_integer


class PolicyTests(unittest.TestCase):
    def test_cache_parameters_accept_one_and_reject_fractional_nonpositive_or_nonfinite_values(self):
        for text in ('1', '2', ' 3 ', '2.0'):
            self.assertEqual(positive_cache_integer(text), int(float(text)))
        for text in ('0.5', '1.5', '0', '-1', 'NaN', 'inf', '', 'abc', '1e999999'):
            with self.subTest(text=text), self.assertRaises(ValueError):
                positive_cache_integer(text)

    def test_modes_monotonic_and_video_has_two_lanes(self):
        budgets = [resource_budget(m, cpus=16, available=8 * 1024 ** 3) for m in range(1, 5)]
        self.assertEqual([b.workers for b in budgets], [4, 8, 12, 16])
        self.assertEqual(sorted(b.memory for b in budgets), [b.memory for b in budgets])
        self.assertEqual(resource_budget(1, video=True, cpus=1, available=1024).workers, 2)
        self.assertEqual(resource_budget(1, cpus=1, available=1024).workers, 1)

    def test_memory_limits_composition_concurrency(self):
        self.assertEqual(composition_workers(12, 128 * 1024 ** 2), 2)
        self.assertEqual(composition_workers(12, 128 * 1024 ** 2, 10000 * 10000), 1)

    def test_two_levels_anchor_trigger_boundaries_and_reverse(self):
        self.assertEqual(cache_window(20, 80, 2, 1), (18, 22))
        outer = cache_window(20, 80, 2, 3)
        self.assertEqual(outer, (14, 26))
        self.assertEqual(cache_window(23, 80, 2, 3, outer), outer)
        self.assertEqual(cache_window(24, 80, 2, 3, outer), (18, 30))
        self.assertEqual(cache_window(16, 80, 2, 3, outer), (10, 22))
        self.assertEqual(cache_window(0, 80, 2, 3, (0, 6)), (0, 6))


class ImageInputTests(unittest.TestCase):
    def test_small_inputs_reuse_headers_and_preserve_exif_and_alpha(self):
        import piexif
        from mulimgviewer.src.image_pipeline import _ImageInputs, mosaic_request_key
        from mulimgviewer.src.utils_img import ImgManager

        with tempfile.TemporaryDirectory() as folder:
            png, jpeg = Path(folder) / 'alpha.png', Path(folder) / 'camera.jpg'
            Image.new('RGBA', (8, 4), (200, 30, 80, 71)).save(png)
            exif = piexif.dump({'0th': {piexif.ImageIFD.Make: b'Camera'}})
            Image.new('RGB', (8, 4), 'red').save(jpeg, exif=exif)
            paths = [str(png), str(jpeg)]
            manager = ImgManager()
            manager.layout_params = [None] * 41
            manager.layout_params[6] = [-1, -1]
            manager.layout_params[17] = [False] * 11 + [True, False]
            manager._video_lazy_frames = True
            manager._image_inputs = inputs = _ImageInputs(None, 1)
            key = mosaic_request_key(manager, None, paths, [], 0, image_inputs=inputs)[0]
            with patch.object(Path, 'is_file', side_effect=AssertionError('Repeated file stat')):
                manager.get_img_list(flist=paths)
            self.assertEqual(manager.full_exif_cache[1]['raw_exif']['0th'][piexif.ImageIFD.Make], b'Camera')
            self.assertEqual(set(inputs.encoded), set(paths))
            # Replacing a source between layout and composition must not mix
            # a new image with the dimensions already used by the mosaic.
            Image.new('RGBA', (33, 31), 'blue').save(png)
            original = manager.img_list[0].convert('RGBA')
            self.assertEqual(original.size, (8, 4))
            self.assertEqual(original.getpixel((0, 0)), (200, 30, 80, 71))
            manager._image_inputs = _ImageInputs(None, 1)
            changed = mosaic_request_key(manager, None, paths, [], 0, image_inputs=manager._image_inputs)
            self.assertNotEqual(key, changed[0])
            manager.get_img_list(flist=paths)
            self.assertEqual(manager.img_list[0].size, (33, 31))

    def test_large_changed_and_over_budget_files_decode_from_disk(self):
        from mulimgviewer.src.image_pipeline import _ImageInputs
        from mulimgviewer.src.canvas import LazyVideoImage

        self.assertEqual(_ImageInputs(None, 1).remaining, 1024**2)
        self.assertEqual(_ImageInputs(None, 32).remaining * 32, 16 * 1024**2)
        with tempfile.TemporaryDirectory() as folder:
            source = Path(folder) / 'image.bmp'
            Image.new('RGB', (161, 160), 'green').save(source)
            size = source.stat().st_size
            for memory, recorded in ((None, size), (None, 100), (1024, 100)):
                with self.subTest(memory=memory, recorded=recorded):
                    inputs = _ImageInputs(memory, 2)
                    before = inputs.remaining
                    inputs.sizes[str(source)] = recorded
                    image = LazyVideoImage(source, image_inputs=inputs)
                    self.assertEqual(image.size, (161, 160))
                    self.assertEqual(image.convert('RGB').getpixel((160, 159)), (0, 128, 0))
                    self.assertEqual(inputs.remaining, before)
                    self.assertFalse(inputs.encoded)

    def test_render_failure_releases_encoded_inputs(self):
        from mulimgviewer.src.image_pipeline import _ImageInputs, MosaicPlan

        inputs = _ImageInputs(4096, 1)
        inputs.encoded['example.jpg'] = b'encoded'
        plan = object.__new__(MosaicPlan)
        with patch.object(plan, '_render', side_effect=OSError('cancelled render')), \
                self.assertRaisesRegex(OSError, 'cancelled render'):
            plan._build(None, (), [], {}, 'original', inputs)
        self.assertFalse(inputs.encoded)


class SharedPageTests(unittest.TestCase):
    def test_retry_file_publication_preserves_linked_source_and_displayed_page(self):
        from mulimgviewer.src.viewer_session import ViewerSession

        with tempfile.TemporaryDirectory() as folder:
            for name, colour in (('a', 'red'), ('b', 'blue')):
                Image.new('RGB', (8, 8), colour).save(Path(folder) / f'{name}.png')
            session = ViewerSession()
            try:
                session.load([folder], dict(choice_input_mode=0, video_mode=False,
                             row_col='1,1', cache_save_format=1))
                first = session.ready_frame(0)
                session.seek(2)
                second = session.ready_frame(1)
                displayed, revision = session.frame, session.revision
                first_bytes = Path(first.path).read_bytes()
                second_bytes = Path(second.path).read_bytes()
                self.assertNotEqual(first_bytes, second_bytes)
                target = session.root / f'page-{revision+1}.png'

                with patch.object(Image, 'open', side_effect=OSError('header unavailable')), \
                        self.assertRaisesRegex(OSError, 'header unavailable'):
                    session._publish_file_page(first)
                self.assertEqual((session.frame, session.revision), (displayed, revision))
                self.assertEqual(displayed.read_bytes(), second_bytes)
                self.assertFalse(target.exists())

                # An interrupted process may already have left this revision
                # linked to an earlier page in a persistent cache directory.
                os.link(first.path, target)
                def partial_copy(source, destination):
                    Path(destination).write_bytes(b'incomplete')
                    raise OSError('copy interrupted')

                with patch('shutil.copyfile', side_effect=partial_copy), \
                        self.assertRaisesRegex(OSError, 'copy interrupted'):
                    session._publish_file_page(second)
                self.assertEqual(target.read_bytes(), first_bytes)
                self.assertEqual(displayed.read_bytes(), second_bytes)
                session._publish_file_page(second)
                self.assertEqual(Path(first.path).read_bytes(), first_bytes)
                self.assertEqual(Path(second.path).read_bytes(), second_bytes)
                self.assertEqual(session.frame.read_bytes(), second_bytes)
                self.assertEqual(session.revision, revision + 1)
            finally:
                session.close()

    def test_retired_video_cannot_rebind_the_image_window_or_pixel_cache(self):
        from concurrent.futures import CancelledError
        from mulimgviewer.src.video_source import page_segments, resolve_video_tools
        from mulimgviewer.src.viewer_session import ViewerSession

        try:
            resolve_video_tools()
        except FileNotFoundError as error:
            self.skipTest(str(error))
        assets = Path(__file__).resolve().parents[1] / 'assets'
        entered, resume = threading.Event(), threading.Event()
        session = ViewerSession(asynchronous=True)
        try:
            def pending_segments(*args):
                # A video continuation uses the shared metadata scheduler and
                # can still be in flight after the video worker pools close.
                if threading.current_thread() is session.processing.scheduler.dispatcher.thread:
                    entered.set()
                    if not resume.wait(30):
                        raise TimeoutError('test did not release video continuation')
                return page_segments(*args)

            options = dict(choice_input_mode=0, cache_save_format=1, row_col='1,1')
            with patch('mulimgviewer.src.video_manager.page_segments', side_effect=pending_segments):
                session.submit_load([str(assets / 'videos' / 'source_001.mp4')],
                                    dict(options, video_mode=True)).result(timeout=10)
                self.assertTrue(entered.wait(5))
                video = session.video_pipeline
                processing = session.processing
                self.assertIs(processing.pixel_cache, video._pixel_cache)
                self.assertIsNotNone(processing.budget.reservation)
                with video._cache_guard:
                    pending = video._window_stitches[(video._window_token, 0)]
                video._pixel_cache.configure(1024)
                frame = Image.new('RGB', (4, 4))
                self.assertTrue(video._pixel_cache.put('frame', frame))
                session.submit_load([str(assets / 'images' / 'source_001')],
                                    dict(options, video_mode=False)).result(timeout=10)
                session.image_pipeline.coordinator.submit(lambda: None).result(timeout=5)
                image_processing = session.processing
                self.assertIsNot(image_processing, processing)
                self.assertIn('image', image_processing.windows)
                resume.set()
                try:
                    pending.result(timeout=5)
                except CancelledError:
                    pass
            self.assertIn('image', image_processing.windows)
            self.assertIsNone(image_processing.budget.reservation)
            self.assertIsNone(getattr(image_processing, 'pixel_cache', None))
            self.assertFalse(video._pixel_cache.put('late', frame))
            self.assertEqual(video._pixel_cache.bytes, 0)
            self.assertTrue(session.image_notice.wait(5))
            self.assertIsNotNone(session.ready_frame(0))
        finally:
            resume.set()
            session.close()

    def test_late_image_publication_cannot_overwrite_a_video_at_the_same_path(self):
        from mulimgviewer.src.cache_layout import page_catalog_path, page_name
        from mulimgviewer.src.video_source import resolve_video_tools
        from mulimgviewer.src.viewer_session import ViewerSession

        try:
            resolve_video_tools()
        except FileNotFoundError as error:
            self.skipTest(str(error))
        assets = Path(__file__).resolve().parents[1] / 'assets'
        entered, resume = threading.Event(), threading.Event()
        with tempfile.TemporaryDirectory() as folder:
            session = ViewerSession(cache_root=Path(folder) / 'cache_frames', asynchronous=True)
            images = session.image_pipeline
            try:
                coordinator = images.coordinator.submit(threading.current_thread).result(timeout=5)

                def pending_name(batch, extension):
                    if threading.current_thread() is coordinator:
                        entered.set()
                        if not resume.wait(30):
                            raise TimeoutError('test did not release image publication')
                    return page_name(batch, extension)

                options = dict(choice_input_mode=0, cache_save_format=1, row_col='1,1')
                with patch('mulimgviewer.src.image_pipeline.page_name', side_effect=pending_name):
                    session.submit_load([str(assets / 'images' / 'source_001')],
                                        dict(options, video_mode=False)).result(timeout=10)
                    self.assertTrue(entered.wait(5))
                    session.submit_load([str(assets / 'videos' / 'source_001.mp4')],
                                        dict(options, video_mode=True)).result(timeout=10)
                    if session.ready_frame(0) is None:
                        self.assertTrue(session.video_notice.wait(5))
                    page = session.ready_frame(0)
                    self.assertIsNotNone(page, session.cfg.video_last_message)
                    path = Path(page.path)
                    self.assertEqual(path, images.directory / page_name(0))
                    pixels, catalog = path.read_bytes(), page_catalog_path(path).read_bytes()
                    resume.set()
                    images.coordinator.submit(lambda: None).result(timeout=5)
                self.assertTrue(path.is_file())
                self.assertEqual(path.read_bytes(), pixels)
                self.assertEqual(page_catalog_path(path).read_bytes(), catalog)
            finally:
                resume.set()
                session.close()


class FakeManager:
    cache_save_format = 1  # These lifecycle tests intentionally assert PNG paths.
    count_per_action = 1
    img_resolution_origin = [32, 24]
    layout_params = [None] * 33
    entered = None
    release = None

    def video_stitch_snapshot(self):
        result = FakeManager()
        result.layout_params = self.layout_params[:]
        return result

    def set_action_count(self, batch):
        self.action_count = batch

    def get_flist(self):
        self.flist = [f'image_{self.action_count}.png']
        return self.flist

    def stitch_images(self, *args, **kwargs):
        if self.entered is not None:
            self.entered.set()
            if not self.release.wait(5):
                raise TimeoutError('test did not release compositor')
        self.img = Image.new('RGB', (32, 24), (self.action_count, 0, 0))
        return 0

    def show_stitch_img_and_customfunc_img(self, custom):
        return self.img


class ImageCacheTests(unittest.TestCase):
    def setUp(self):
        self.temp = tempfile.TemporaryDirectory()
        self.messages = queue.Queue()
        self.events = []
        self.pipeline = ImagePipeline(Path(self.temp.name) / 'stitch_cache',
            lambda *args: self.events.append(args), lambda f, *args: self.messages.put((f, args)))

    def tearDown(self):
        self.pipeline.close()
        for pool in (self.pipeline.coordinator, self.pipeline.pool, self.pipeline.display):
            if pool:
                pool.shutdown(wait=True)
        self.pipeline.processing.cleanup_future.result(timeout=5)
        self.temp.cleanup()

    def pump(self, predicate):
        deadline = time.monotonic() + 8
        while time.monotonic() < deadline:
            try:
                callback, args = self.messages.get(timeout=.01)
                callback(*args)
            except queue.Empty:
                pass
            if predicate():
                return
        self.fail(f'pipeline did not settle: {self.pipeline.last_error}')

    def request(self, batch=20, context='first', budget=4, memory=2 * 1024 ** 3, multiplier=3):
        self.pipeline.request(FakeManager(), [], False, context, batch, 80, 2, multiplier, budget, memory)

    def settle(self, start, end):
        expected = set(range(start, end + 1))
        self.pump(lambda: set(self.pipeline.cache) == expected and not self.pipeline.running
                  and not self.pipeline._pump_queued)

    def test_thirteen_pngs_use_video_names_and_cleanup_only_owned_files(self):
        self.pipeline.directory.mkdir()
        video = self.pipeline.directory / 'page_000071.png'
        video.write_bytes(b'video cache')
        self.request()
        self.settle(14, 26)
        self.assertEqual(self.pipeline.workers, 4)
        self.assertEqual(len(list(self.pipeline.directory.glob('page_*.png'))), 14)
        self.request(23)
        self.settle(14, 26)
        self.request(24)
        self.settle(18, 30)
        self.assertEqual(len(list(self.pipeline.directory.glob('page_*.png'))), 14)
        self.assertTrue(video.exists())

    def test_request_returns_while_composition_blocked_and_stale_work_is_rejected(self):
        entered, release = threading.Event(), threading.Event()
        try:
            with patch.object(FakeManager, 'entered', entered), patch.object(FakeManager, 'release', release):
                self.request()
                self.assertTrue(entered.wait(3))
                started = time.perf_counter()
                self.request(50, 'replacement', budget=2)
                self.assertLess(time.perf_counter() - started, .1)
                generation = self.pipeline.generation
                release.set()
                self.settle(44, 56)
                self.assertEqual(self.pipeline.workers, 2)
                self.assertEqual(self.pipeline.generation, generation)
                self.assertTrue(all(Path(entry[0]).name == f'page_{batch+1:06d}.png'
                                    for batch, entry in self.pipeline.cache.items()))
                self.assertEqual(len(list(self.pipeline.directory.glob('page_*.png'))), 13)
        finally:
            release.set()

    def test_jump_prefetch_starts_with_one_neighbour_then_refills_the_window(self):
        self.request()
        self.settle(14, 26)
        entered, release = threading.Event(), threading.Event()
        original = FakeManager.stitch_images

        def pause_prefetch(manager, *args, **kwargs):
            if manager.action_count != 50:
                entered.set()
                if not release.wait(5):
                    raise TimeoutError('test did not release prefetch')
            return original(manager, *args, **kwargs)

        with patch.object(FakeManager, 'stitch_images', pause_prefetch):
            try:
                self.request(50)
                self.assertTrue(entered.wait(3))
                with self.pipeline.lock:
                    self.assertIn(50, self.pipeline.cache)
                    self.assertEqual(set(self.pipeline.running), {(self.pipeline.generation, 51)})
            finally:
                release.set()
            self.settle(44, 56)

    def test_cached_reversal_coalesces_prefetch_without_blocking_display_or_misses(self):
        self.request(20, multiplier=1)
        self.settle(18, 22)
        self.request(21, multiplier=1)
        self.settle(19, 23)
        waiting = threading.Event()
        condition = self.pipeline._window_changed
        wait = condition.wait

        def observe(delay):
            waiting.set()
            return wait(delay)

        with patch.object(self.pipeline, '_REVERSAL_GRACE', 60), patch.object(condition, 'wait', observe):
            self.request(20, multiplier=1)
            self.assertTrue(waiting.wait(3))
            displayed = []
            self.assertTrue(self.pipeline.prepare_display(20, lambda *args: displayed.append(args[0])))
            self.pump(lambda: displayed == [20])
            self.assertEqual(set(self.pipeline.cache), set(range(19, 24)))
            self.request(50, multiplier=1)
            self.settle(48, 52)

    def test_supply_measures_published_pages_excludes_cache_hits_and_resets_on_refresh(self):
        self.request()
        self.settle(14, 26)
        pacer = self.pipeline.supply_pacer
        period = pacer.supply_period()
        self.assertIsNotNone(period)
        self.assertGreater(period, 0)
        with pacer.lock:
            samples = list(pacer.samples)
            self.assertFalse(pacer.pending)
        self.request()
        self.settle(14, 26)
        self.assertEqual(pacer.supply_period(), period)
        with pacer.lock:self.assertEqual(list(pacer.samples), samples)
        self.pipeline.invalidate()
        self.assertIsNone(pacer.supply_period())

    def test_cached_pixels_load_off_request_thread_and_corrupt_cache_recovers(self):
        self.request()
        self.settle(14, 26)
        Path(self.pipeline.cache[20][0]).write_bytes(b'broken PNG')
        delivered = []
        self.assertTrue(self.pipeline.prepare_display(20, lambda *args: delivered.append(args)))
        self.pump(lambda: bool(delivered))
        self.assertIsNotNone(delivered[0][-1])
        self.settle(14, 26)
        self.pipeline.prepare_display(20, lambda *args: delivered.append(args))
        self.pump(lambda: len(delivered) == 2)
        self.assertEqual(delivered[1][2][0].getpixel((0, 0))[0], 20)
        self.assertEqual(delivered[1][3]['flist'], ['image_20.png'])
        self.assertIsNone(delivered[1][-1])

    def test_returning_to_a_discarded_display_request_loads_it_again(self):
        self.request()
        self.settle(14, 26)
        delivered = []

        def display(batch):
            self.request(batch)
            self.assertTrue(self.pipeline.prepare_display(batch, lambda *args: delivered.append(args[0])))

        display(20)
        self.pump(lambda: delivered == [20])
        display(21)
        display(20)  # Return before dispatching page 21's completion.
        self.pump(lambda: self.pipeline.display_future is None)
        self.assertEqual(delivered, [20])
        self.assertIsNone(self.pipeline.display_key)
        display(21)
        self.pump(lambda: delivered == [20, 21])

    def test_returning_to_an_evicted_page_delivers_the_rebuilt_pixels(self):
        for batch, pending in ((20, False), (21, True)):
            with self.subTest(pending=pending):
                self.request(batch, multiplier=1)
                self.settle(batch - 2, batch + 2)
                delivered = []
                callbacks = queue.Queue()
                # Hold the first completion until after the round trip, or
                # deliver it now to leave this page visible during the jump.
                with patch.object(self.pipeline, 'dispatch', callbacks.put):
                    self.assertTrue(self.pipeline.prepare_display(batch, lambda *args, append=delivered.append: append('old')))
                    complete = callbacks.get(timeout=3)
                if not pending:
                    complete()
                    self.assertEqual(delivered, ['old'])
                    delivered.clear()

                self.request(50, multiplier=1)
                self.settle(48, 52)
                self.request(batch, multiplier=1)  # Page 50 was never painted.
                self.settle(batch - 2, batch + 2)
                self.assertTrue(self.pipeline.prepare_display(batch, lambda *args, append=delivered.append: append('new')))
                if pending:
                    complete()
                self.pump(lambda: self.pipeline.display_future is None)
                self.assertEqual(delivered, ['new'])

    def test_source_catalog_failure_reports_the_page_and_allows_retry(self):
        with patch('mulimgviewer.src.image_pipeline.write_source_catalog',
                   side_effect=OSError('catalog unavailable')):
            self.request()
            self.pipeline.coordinator.submit(lambda: None).result(timeout=5)
            self.assertFalse(self.pipeline._pump_queued)
            self.assertIn(20, self.pipeline.failed)
            self.pump(lambda: bool(self.events))
        self.assertEqual(self.events, [(20, self.pipeline.generation, 'catalog unavailable')])
        with patch('mulimgviewer.src.image_pipeline.write_source_catalog') as write:
            self.request()
            self.settle(14, 26)
            write.assert_called_once()
        self.assertNotIn(20, self.pipeline.failed)

    def test_page_catalog_failure_does_not_start_a_retry_loop(self):
        def write(path, batch, *args):
            if batch == 20:
                raise OSError('page unavailable')

        with patch('mulimgviewer.src.image_pipeline.write_page_catalog', side_effect=write) as publish:
            self.request()
            self.pump(lambda: bool(self.events) and not self.pipeline.running and not self.pipeline._pump_queued)
            self.assertIn(20, self.pipeline.failed)
            self.assertNotIn(20, self.pipeline.cache)
            self.assertEqual(self.events, [(20, self.pipeline.generation, 'page unavailable')])
            self.assertEqual(sum(call.args[1] == 20 for call in publish.call_args_list), 1)
        self.request()
        self.settle(14, 26)

    def test_source_replaced_during_catalog_write_does_not_lose_the_new_request(self):
        entered, resume = threading.Event(), threading.Event()

        def write(*args, **kwargs):
            if not entered.is_set():
                entered.set()
                if not resume.wait(5):
                    raise TimeoutError('test did not release catalog writer')
                raise OSError('old source unavailable')

        with patch('mulimgviewer.src.image_pipeline.write_source_catalog', side_effect=write) as publish:
            try:
                self.request()
                self.assertTrue(entered.wait(3))
                self.request(50, 'replacement')
            finally:
                resume.set()
            self.settle(44, 56)
            self.assertEqual(publish.call_count, 2)
            self.assertEqual(self.events, [(50, self.pipeline.generation, None)])

    def test_stale_image_plan_cannot_replace_the_first_video_window(self):
        entered, resume = threading.Event(), threading.Event()
        processing = self.pipeline.processing
        epoch = ('video', ('clip.mp4',), 0)

        def image_names(template):
            entered.set()
            if not resume.wait(5):
                raise TimeoutError('test did not release image plan')
            return {'image'}

        with patch('mulimgviewer.src.image_pipeline.active_cache_names', side_effect=image_names):
            try:
                self.request()
                self.assertTrue(entered.wait(3))
                self.pipeline.invalidate()
                processing.set_window('video', epoch, (0, 0), 0, {'original'}, direction=1)
            finally:
                resume.set()
            self.pipeline.coordinator.submit(lambda: None).result(timeout=5)
        self.assertTrue(processing.node_valid('video', epoch, 0, 'original'))
        self.assertEqual(processing.video_focus, (epoch, 0, 1))

    def test_cleanup_retries_a_busy_page_on_the_next_request(self):
        self.request()
        self.settle(14, 26)
        busy = Path(self.pipeline.cache[20][0])
        unlink = Path.unlink

        def locked(path, *args, **kwargs):
            if path == busy:
                raise PermissionError('reader still active')
            return unlink(path, *args, **kwargs)

        with patch.object(Path, 'unlink', locked):
            self.pipeline.invalidate()
            self.pump(lambda: not self.pipeline._pump_queued)
            self.assertTrue(busy.exists())
            self.assertIn(busy, self.pipeline._published_files)
        self.request(60)
        self.settle(54, 66)
        self.assertFalse(busy.exists())
        self.assertNotIn(busy, self.pipeline._published_files)

    def test_mode_switch_cleanup_preserves_replaced_video_file_and_removes_legacy_names(self):
        self.pipeline.directory.mkdir()
        legacy = self.pipeline.directory / 'image_old_batch_20.png'
        legacy.write_bytes(b'old image cache')
        self.request()
        self.settle(14, 26)
        self.assertFalse(legacy.exists())
        current = self.pipeline.directory / 'page_000021.png'
        replacement = self.pipeline.directory / 'video.tmp'
        replacement.write_bytes(b'new video cache')
        replacement.replace(current)
        self.pipeline.invalidate()
        self.pump(lambda: not self.pipeline._pump_queued and not self.pipeline._published_files)
        self.assertEqual(current.read_bytes(), b'new video cache')
        self.assertEqual(list(self.pipeline.directory.glob('page_*.png')), [current])

    def test_memory_budget_resizes_without_losing_window(self):
        self.request()
        self.settle(14, 26)
        self.request(memory=64 * 1024 ** 2)
        self.pump(lambda: self.pipeline.workers == 1 and not self.pipeline._pump_queued)
        self.assertEqual(len(self.pipeline.cache), 13)

    def test_failed_page_can_be_retried_without_changing_layout(self):
        original = FakeManager.stitch_images
        def fail_current(manager, *args, **kwargs):
            return 1 if manager.action_count == 20 else original(manager, *args, **kwargs)
        with patch.object(FakeManager, 'stitch_images', fail_current):
            self.request()
            self.pump(lambda: 20 in self.pipeline.failed and not self.pipeline.running)
        generation = self.pipeline.generation
        self.request()
        self.settle(14, 26)
        self.assertEqual(generation, self.pipeline.generation)
        self.assertNotIn(20, self.pipeline.failed)


if __name__ == '__main__':
    unittest.main()
