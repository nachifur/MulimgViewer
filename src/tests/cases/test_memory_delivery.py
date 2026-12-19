"""Exercise page publication without opening a browser or a native window."""
import json
import queue
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from io import BytesIO
from pathlib import Path
from time import monotonic
from unittest.mock import patch
from urllib.error import HTTPError
from urllib.request import ProxyHandler, Request, build_opener

from PIL import Image

from mulimgviewer.browser.app import start
from mulimgviewer.browser.browser_controls import BrowserSession
from mulimgviewer.src.cache_layout import save_cache_image
from mulimgviewer.src.video_manager import VideoManager
from mulimgviewer.src.viewer_backend import PageEncoding
from mulimgviewer.src.viewer_session import ViewerSession


SOURCE = Path(__file__).resolve().parents[1] / 'assets' / 'videos' / 'source_001.mp4'
SETTINGS = dict(video_mode=True, choice_input_mode=2, row_col='1,1', row_col_one_img='1,1',
                title_show=False, show_magnifer=False, show_scale='1,1', img_resolution='32,24',
                cache_frames='1', cache_multiplier='1', video_defer_original_frames=True)


class PageEncodingTests(unittest.TestCase):
    def test_concurrent_consumers_share_one_successful_encoding_and_can_retry(self):
        image = Image.new('RGBA', (17, 13), (23, 31, 249, 98))
        for extension in ('png', 'jpeg'):
            with self.subTest(extension=extension), BytesIO() as expected:
                save_cache_image(image, expected, extension, jpeg_quality=74, png_level=6)
                source = PageEncoding(image, extension, 74, 6)
                with patch('mulimgviewer.src.cache_layout.save_cache_image', side_effect=OSError('interrupted')), \
                        self.assertRaisesRegex(OSError, 'interrupted'):
                    source.get_bytes()
                with patch('mulimgviewer.src.cache_layout.save_cache_image', wraps=save_cache_image) as encode, \
                        ThreadPoolExecutor(4) as readers:
                    payloads = list(readers.map(lambda _, source=source: source.get_bytes(), range(12)))
                self.assertEqual(encode.call_count, 1)
                self.assertEqual(payloads[0], expected.getvalue())
                self.assertTrue(all(data is payloads[0] for data in payloads))

    def test_tiles_alpha_and_pixel_reads_match_full_response_without_png_roundtrip(self):
        session = BrowserSession()
        self.addCleanup(session.close)
        image = Image.new('RGBA', (8201, 3), (29, 59, 101, 173))
        image.putpixel((8200, 2), (11, 1, 255, 38))
        for revision, extension in enumerate(('png', 'jpeg'), 1):
            with self.subTest(extension=extension):
                session.revision = revision
                session.frame = source = PageEncoding(image, extension, 71, 1)
                session.canvas_info = image.size, image.mode
                session._canvas_tiles.set_source(source)
                current = str(revision)
                with patch.object(source, 'get_bytes', wraps=source.get_bytes) as encode:
                    tile = session.published_canvas_tile(current, 8192, 0)
                    pixel = session.published_canvas_pixel(current, 8200, 2)
                    self.assertEqual(encode.call_count, int(extension == 'jpeg'))
                with Image.open(BytesIO(tile)) as edge, Image.open(BytesIO(source.get_bytes())) as full:
                    expected = full.convert('RGBA').crop((8192, 0, 8201, 3))
                    self.assertEqual(edge.convert('RGBA').tobytes(), expected.tobytes())
                    self.assertEqual(pixel, expected.getpixel((8, 2)))
                with self.assertRaises(FileNotFoundError):
                    session.published_canvas_tile(str(revision - 1), 0, 0)
                with self.assertRaises(ValueError):
                    session.published_canvas_pixel(current, 8201, 0)


class BrowserPaintTests(unittest.TestCase):
    def test_paint_ack_handles_overlap_interruptions_and_legacy_clients(self):
        session = BrowserSession(asynchronous=True)
        self.addCleanup(session.close)
        session.cfg.video_mode = True
        session.playing = True

        def submit(revision, batch):
            session.revision, session.presented_batch = revision, batch
            session.acknowledge_display(revision)
            self.assertFalse(session.awaiting_presentation())

        with patch('mulimgviewer.browser.browser_controls.perf_counter', return_value=9.), \
                patch.object(session.resource_monitor, 'frame_presented') as present:
            session.report_browser_paint('0,0')
            submit(7, 19)
            present.assert_not_called()
            # The renderer has already advanced when the prior paint arrives.
            session.revision, session.presented_batch = 8, 20
            session.report_browser_paint('7,0.125')
            session.report_browser_paint('7,0.125')
            present.assert_called_once_with(19, session.direction, now=8.875)
            submit(8, 20)
            session._navigation_revision += 1
            session.report_browser_paint('8,0.02')
            self.assertEqual(present.call_count, 1)
            # A hidden page can be superseded without any paint or FPS event.
            submit(9, 23)
            session.report_browser_paint('8,0.04')
            submit(10, 24)
            session.report_browser_paint('9,0.02')
            session.report_browser_paint('10,nan')
            self.assertEqual(present.call_count, 1)
            session.report_browser_paint('10,0.25')
            present.assert_called_with(24, session.direction, now=8.75)
            session.report_browser_paint('11,0.0625')
            submit(11, 25)
            present.assert_called_with(25, session.direction, now=8.9375)
            submit(12, 26)
            session.toggle_playback()
            session.report_browser_paint('12,0')
            self.assertEqual(present.call_count, 3)
            session.toggle_playback()
            session.report_browser_paint(None)
            submit(13, 27)
            present.assert_called_with(27, session.direction)
            self.assertEqual(present.call_count, 4)


class MemoryDeliveryTests(unittest.TestCase):
    def test_blocking_close_does_not_join_writer_under_session_lock(self):
        session = ViewerSession(frame_output='pixels')
        writer = session.video_pipeline._raw_writer
        running, release, completed = threading.Event(), threading.Event(), threading.Event()

        def work():
            running.set()
            release.wait(5)

        def finish(_):
            # Like a pending canvas edit, the callback must lock the session
            # before checking its revision. Bound the wait if the bug returns.
            if session.lock.acquire(timeout=2):
                try:
                    if session.is_closed:
                        completed.set()
                finally:
                    session.lock.release()

        shutdown = writer.shutdown

        def join(*args, **kwargs):
            release.set()
            return shutdown(*args, **kwargs)

        try:
            future = writer.pool.submit(work)
            self.assertTrue(running.wait(5))
            future.add_done_callback(finish)
        finally:
            with patch.object(writer, 'shutdown', join):
                session.close(wait=True)
        self.assertTrue(completed.is_set())

    @contextmanager
    def blocked_commit(self):
        entered, release = threading.Event(), threading.Event()
        commit = VideoManager._commit_page

        def delayed(manager, page, config, canvas):
            if page.batch == 0:
                entered.set()
                if not release.wait(15):
                    raise TimeoutError('The client did not release the cache writer')
            return commit(manager, page, config, canvas)

        with patch.object(VideoManager, '_commit_page', delayed):
            try:
                yield entered
            finally:
                release.set()

    def committed_path(self, session):
        deadline = monotonic() + 10
        while monotonic() < deadline:
            session.video_notice.clear()
            page = session.ready_frame(0)
            if page is not None and page.path is not None:
                return Path(page.path)
            session.video_notice.wait(.05)
        self.fail('Page file did not commit')

    def test_failed_write_before_first_poll_reports_cache_error_and_keeps_pixels(self):
        session = BrowserSession(asynchronous=True)
        self.addCleanup(session.close)
        session.memory_frames = True
        with patch.object(VideoManager, '_commit_page', side_effect=OSError('disk unavailable')):
            session.load([str(SOURCE)], dict(SETTINGS, cache_save_format=1))
            video = session.video_pipeline
            deadline = monotonic() + 10
            while not video.cache_write_error and monotonic() < deadline:
                session.video_notice.wait(.05)
                session.video_notice.clear()
            self.assertIn('disk unavailable', video.cache_write_error)
            page = session.collect_frame()
            self.assertIsNotNone(page)
            self.assertIsNone(page.path)
            self.assertIsNone(session.published_canvas_file(str(session.revision)))
            self.assertIsNone(video._cached_batch_path(0))
            self.assertTrue(session.current_page_displayed())
            self.assertFalse(session.waiting_for_page)
            self.assertIn('disk unavailable', session.status_fields()[2][0])
            with Image.open(BytesIO(page.encoding.get_bytes())) as full:
                self.assertEqual(full.convert('RGBA').tobytes(), page.pixels.convert('RGBA').tobytes())

    def test_pixel_presenter_paints_once_before_commit_and_can_pause(self):
        pending, painted = queue.Queue(), []
        session = ViewerSession(frame_output='pixels', dispatch=lambda fn, *args: pending.put((fn, args)))
        self.addCleanup(session.close)
        session.bind_pixel_presenter(lambda batch, original, drawable, rgba: painted.append((batch, rgba)), lambda: None)
        with self.blocked_commit() as entered:
            session.load([str(SOURCE)], dict(SETTINGS, cache_save_format=1))
            self.assertTrue(entered.wait(10), session.cfg.video_last_message)
            page = session.ready_frame(0)
            self.assertIsNone(page.path)
            session.toggle_playback()
            deadline = monotonic() + 5
            while not painted and monotonic() < deadline:
                callback, args = pending.get(timeout=5)
                callback(*args)
            self.assertEqual(painted, [(0, page.pixels.convert('RGBA').tobytes())])
            self.assertEqual(session._acknowledged_revision, session.revision)
            revision = session.revision
            session.toggle_playback()
            self.assertFalse(session.playing)
            self.assertIsNone(session.ready_frame(0).path)
        path = self.committed_path(session)
        with Image.open(path) as saved:
            self.assertEqual(saved.convert('RGBA').tobytes(), painted[0][1])
        session.request_current_pixels(submitted=True)
        self.assertFalse(session.waiting_for_page)
        self.assertEqual((session.revision, len(painted)), (revision, 1))

    def test_http_combined_reply_and_pixel_lookup_precede_jpeg_commit(self):
        session = BrowserSession()
        self.addCleanup(session.close)
        with patch('webbrowser.open'):
            server = start(session)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client = build_opener(ProxyHandler({}))

        def get(route, **headers):
            request = Request('http://' + server.address + route, headers={'X-Viewer': '1', **headers})
            with client.open(request, timeout=5) as response:
                return response.headers, response.read()

        with self.blocked_commit() as entered:
            session.load([str(SOURCE)], dict(SETTINGS, cache_save_format=0, cache_quality_follow_save=False,
                                             cache_jpg_quality=73))
            self.assertTrue(entered.wait(10), session.cfg.video_last_message)
            session.toggle_playback()
            headers, body = get('/state', **{'X-Presented': '0', 'X-Viewer-Frame': '1'})
            state = json.loads(headers['X-Viewer-State'])
            self.assertTrue(state['awaiting_presentation'])
            revision = str(state['revision'])
            self.assertIsNone(session.published_canvas_file(revision))
            self.assertEqual(headers.get_content_type(), 'image/jpeg')
            self.assertEqual(get('/frame/' + revision)[1], body)
            with Image.open(BytesIO(body)) as full:
                self.assertEqual(json.loads(get('/pixel/' + revision + '/5/7')[1]),
                                 list(full.convert('RGBA').getpixel((5, 7))))
            with self.assertRaises(HTTPError) as stale:
                get('/frame/0')
            self.assertEqual(stale.exception.code, 404)
            with patch.object(session.resource_monitor, 'frame_presented') as presented, \
                    patch.object(session, 'tick', return_value=False):
                get('/state', **{'X-Presented': '0', 'X-Viewer-Paint': '0,0'})
                self.assertTrue(session.awaiting_presentation())
                get('/state', **{'X-Presented': revision, 'X-Viewer-Paint': '0,0'})
                self.assertFalse(session.awaiting_presentation())
                get('/state')  # A status observer must not cancel an outstanding paint.
                presented.assert_not_called()
                for _ in range(2):
                    get('/state', **{'X-Presented': revision, 'X-Viewer-Paint': revision + ',0.02'})
                self.assertEqual(presented.call_count, 1)
                self.assertEqual(presented.call_args.args, (0, session.direction))
            session.toggle_playback()
            self.assertFalse(session.playing)
            self.assertIsNone(session.ready_frame(0).path)
        self.assertEqual(self.committed_path(session).read_bytes(), body)
        self.assertEqual(get('/frame/' + revision)[1], body)
        self.assertEqual(str(session.revision), revision)
