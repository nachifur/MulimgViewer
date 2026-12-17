"""Local browser commands use the real renderer and exporter without a wx window."""
from pathlib import Path
import sys
import subprocess
import shutil
import tempfile
import unittest

import wx
from PIL import Image

ASSETS = Path(__file__).resolve().parents[1] / 'assets'
sys.path[:0] = [str(ASSETS.parents[1] / 'src'), str(ASSETS.parent)]
from support.fixture_recipe import expected_pair
from mulimgviewer.browser.browser_controls import BrowserSession


class BrowserWorkspaceTests(unittest.TestCase):
    def setUp(self):
        self.session = BrowserSession()
        self.addCleanup(self.session.close)

    def test_command_receipts_preserve_results_failures_and_pending_requests(self):
        from mulimgviewer.browser.command_receipts import CommandReceipts

        receipts = CommandReceipts(max_items=2, max_bytes=8)
        self.assertEqual(receipts.read('missing'), ('unknown', None))
        receipts.begin('loading')
        self.assertEqual(receipts.read('loading'), ('pending', None))
        receipts.begin('failed')
        receipts.finish('failed', 400, b'bad', 'text/plain', True)
        with self.assertRaises(ValueError):
            receipts.begin('failed')
        receipts.finish('failed', 200, b'wrong', 'text/plain')
        self.assertEqual(receipts.read('failed'), ('complete', (400, b'bad', 'text/plain', True)))
        receipts.begin('new')
        self.assertEqual(receipts.read('failed'), ('unknown', None))
        self.assertEqual(receipts.read('loading'), ('pending', None))
        with self.assertRaises(RuntimeError):
            receipts.begin('too-many')
        receipts.finish('new', 200, b'12345', 'text/plain')
        receipts.finish('loading', 204, b'', 'text/plain')
        receipts.abandon('loading')
        self.assertEqual(receipts.read('loading')[0], 'complete')
        receipts.begin('large')
        receipts.finish('large', 200, b'123456789', 'text/plain')
        self.assertEqual(receipts.read('large')[0], 'unknown')
        receipts.begin('aborted')
        receipts.abandon('aborted')
        self.assertEqual(receipts.read('aborted')[0], 'unknown')
        other_session = CommandReceipts()
        self.assertEqual(other_session.read('loading')[0], 'unknown')
        with self.assertRaises(ValueError):
            receipts.begin('x' * 65)

    def test_command_receipts_evict_old_replies_when_the_byte_budget_is_reached(self):
        from mulimgviewer.browser.command_receipts import CommandReceipts

        receipts = CommandReceipts(max_items=10, max_bytes=5)
        for identifier in ('first', 'second', 'third'):
            receipts.begin(identifier)
            receipts.finish(identifier, 200, b'abc', 'text/plain')
        self.assertEqual(receipts.read('first')[0], 'unknown')
        self.assertEqual(receipts.read('second')[0], 'unknown')
        self.assertEqual(receipts.read('third')[0], 'complete')

    def test_cache_policy_returns_shared_control_state(self):
        from types import SimpleNamespace
        from unittest.mock import patch

        choices = {field['name']: field['choices'] for field in self.session.fields()}
        self.assertEqual(choices['cache_save_format'], ['JPG (lossy)', 'PNG (lossless)', 'Auto'])
        self.assertEqual(choices['cache_png_compression'], ['Fast', 'Balanced', 'Smaller file'])
        fields = dict(cache_save_format=1, cache_png_compression=2)
        feedback = self.session.handle(dict(action='cache-policy', settings=fields))
        self.assertTrue(feedback['png_choice'])
        self.assertFalse(feedback['jpg_slider'])
        self.assertEqual(feedback['png_level'], 9)
        fields.update(cache_png_compression_follow_save=True, png_compression=1)
        feedback = self.session.handle(dict(action='cache-policy', settings=fields))
        self.assertFalse(feedback['png_choice'])
        self.assertEqual(feedback['png_level'], 6)
        fields.update(cache_save_format=2, cache_quality_follow_save=False)
        with patch('mulimgviewer.src.image_encoding.disk_usage', return_value=SimpleNamespace(free=0)):
            feedback = self.session.handle(dict(action='cache-policy', settings=fields))
        self.assertTrue(feedback['jpg_slider'])
        self.assertEqual(feedback['format_label'], 'JPG (lossy)')
        self.assertFalse(feedback['applied'])

    def test_browser_start_retries_an_unusable_os_assigned_port(self):
        from unittest.mock import Mock, patch
        from mulimgviewer.browser import app

        blocked, usable = Mock(server_port=5060), Mock(server_port=51234)
        with patch.object(app, 'ViewerServer', side_effect=[blocked, usable]), \
                patch.object(app.webbrowser, 'open') as launch:
            server = app.start(self.session)
        self.assertIs(server, usable)
        blocked.server_close.assert_called_once_with()
        blocked.serve_forever.assert_not_called()
        launch.assert_called_once_with('http://127.0.0.1:51234/')

        with patch.object(app, 'ViewerServer', return_value=blocked), \
                patch.object(app.webbrowser, 'open') as launch:
            with self.assertRaisesRegex(OSError, 'local port'):
                app.start(self.session)
        launch.assert_not_called()

    def test_standalone_start_opens_the_viewer_directly_and_handles_launch_failure(self):
        from unittest.mock import patch
        from urllib.request import ProxyHandler, build_opener
        from mulimgviewer.browser import app

        for launch_error in (None, OSError('Browser was removed')):
            with self.subTest(launch_error=launch_error):
                with patch.object(app, '_standalone_browser', return_value='browser'), \
                        patch.object(app.subprocess, 'Popen', side_effect=launch_error) as spawn, \
                        patch.object(app.webbrowser, 'open') as open_tab:
                    server = app.start(self.session, standalone=True)
                try:
                    url = 'http://' + server.address + '/'
                    self.assertEqual(spawn.call_count, 1)
                    args = spawn.call_args.args[0]
                    self.assertEqual(args[:2], ['browser', '--app=' + url + 'window'])
                    profile = Path(args[2].split('=', 1)[1])
                    self.assertIn('--disable-background-mode', args)
                    if launch_error:
                        open_tab.assert_called_once_with(url)
                        self.assertIsNone(server.browser_process)
                        self.assertFalse(profile.exists())
                    else:
                        open_tab.assert_not_called()
                        self.assertTrue(profile.is_dir())
                        server.wait_for_window()
                        spawn.return_value.wait.assert_called_once_with()
                        spawn.return_value.poll.return_value = 0
                    client = build_opener(ProxyHandler({}))
                    with client.open(url + 'window', timeout=5) as popup, client.open(url, timeout=5) as tab:
                        self.assertEqual(popup.read(), tab.read())
                finally:
                    server.shutdown()
                    server.server_close()
                self.assertFalse(profile.exists())

    def test_fallback_waits_for_last_tab_and_allows_reload(self):
        from threading import Event, Thread
        from unittest.mock import patch
        from urllib.request import Request, ProxyHandler, build_opener
        from mulimgviewer.browser import app

        with patch.object(app, '_standalone_browser', return_value=None), patch('webbrowser.open'):
            server = app.start(self.session, standalone=True)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        server.tab_close_grace = .8
        client = build_opener(ProxyHandler({}))
        origin = 'http://' + server.address

        def send(tab, *, close=False):
            headers = {'X-Viewer': '1', 'Origin': origin, 'X-Viewer-Tab': tab,
                       'Content-Type': 'application/json'}
            route = '/tab-close' if close else '/layout'
            with client.open(Request(origin + route, b'{}' if close else None, headers), timeout=3) as response:
                self.assertEqual(response.status, 204 if close else 200)

        exit_ready = Event()

        def wait_for_exit():
            server.wait_for_window()
            exit_ready.set()

        send('original')
        send('second')
        Thread(target=wait_for_exit, daemon=True).start()
        send('original', close=True)
        self.assertFalse(exit_ready.wait(.85))
        send('second', close=True)
        send('reloaded')
        self.assertFalse(exit_ready.wait(.85))
        send('reloaded', close=True)
        send('reloaded')  # Late polls from the closed document cannot reopen it.
        self.assertTrue(exit_ready.wait(3))

    def test_isolated_tabs_have_independent_sources_configuration_and_index_scopes(self):
        import json
        from unittest.mock import patch
        from urllib.error import HTTPError
        from urllib.request import Request, ProxyHandler, build_opener
        from mulimgviewer.browser.app import start

        with patch('webbrowser.open'):
            server = start(self.session, tab_session_factory=BrowserSession)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client = build_opener(ProxyHandler({}))
        origin = 'http://' + server.address

        def send(tab, route, data=None):
            headers = {'X-Viewer': '1', 'Origin': origin, 'X-Viewer-Tab': tab,
                       'Content-Type': 'application/json'}
            request = Request(origin + route, None if data is None else json.dumps(data).encode(), headers)
            with client.open(request, timeout=5) as response:
                return json.load(response) if response.status == 200 else None

        send('first', '/layout')
        send('first', '/command', {'action': 'open', 'paths': [str(ASSETS / 'images/source_001')]})
        send('first', '/configuration', {'action': 'draft', 'revision': 1, 'output': {'show_scale': '0.7,0.7'}})
        self.assertGreater(send('first', '/state')['total'], 0)
        self.assertEqual(send('second', '/state')['total'], 0)
        second = server.session_for_tab('second')
        self.assertNotEqual(self.session.root, second.root)
        self.assertNotEqual(second.configuration_values()['show_scale'], '0.7,0.7')

        scope = send('first', '/index', {'open_view': True})['scope']
        with self.assertRaises(HTTPError) as wrong_tab:
            send('second', '/index', {'scope': scope, 'view': 2})
        self.assertEqual(wrong_tab.exception.code, 409)

        send('second', '/command', {'action': 'open', 'paths': [str(ASSETS / 'images/source_002')]})
        self.assertNotEqual(self.session.sources, second.sources)
        send('first', '/tab-close', {})
        self.assertTrue(self.session.is_closed)
        with self.assertRaises(HTTPError) as closed:
            send('first', '/state')
        self.assertEqual(closed.exception.code, 410)
        self.assertGreater(send('second', '/state')['total'], 0)

    def test_closed_tab_persists_final_draft_before_ignoring_late_requests(self):
        from contextlib import closing
        import json
        from unittest.mock import patch
        from urllib.request import Request, ProxyHandler, build_opener
        from mulimgviewer.browser import app

        config = self.session.root / 'session.json'
        with closing(BrowserSession(config)) as session, patch('webbrowser.open'):
            server = app.start(session)
            try:
                client = build_opener(ProxyHandler({}))
                origin = 'http://' + server.address
                headers = {'X-Viewer': '1', 'Origin': origin, 'X-Viewer-Tab': 'closing-tab',
                           'Content-Type': 'application/json'}

                def send(route, data, expected):
                    request = Request(origin + route, json.dumps(data).encode(), headers)
                    with client.open(request, timeout=3) as response:
                        self.assertEqual(response.status, expected)

                applied = session.options['show_scale']
                earlier = dict(action='draft', revision=1, output={'show_scale': '0.5,0.5'})
                last = dict(action='draft', revision=2, output={'show_scale': '0.7,0.7'})
                send('/tab-close', {'draft': last}, 204)
                send('/configuration', earlier, 200)
                self.assertEqual(session.options['show_scale'], applied)
                self.assertEqual(session.configuration_values()['show_scale'], '0.7,0.7')
                saved = json.loads(config.read_text(encoding='utf-8'))
                self.assertEqual(saved['output']['show_scale'], '0.7,0.7')
            finally:
                server.shutdown()
                server.server_close()

    def test_restored_configuration_rejects_a_late_draft_from_the_same_tab(self):
        session = self.session
        data = {'action': 'draft', 'revision': 1, 'output': {'row_col': '3,4'}}
        session.configuration(data, tab='tab')
        restored = session.configuration({'action': 'reset', 'revision': 2}, tab='tab')['output']['row_col']
        session.configuration(data, tab='tab')
        self.assertEqual(session.configuration_values()['row_col'], restored)
        session.configuration({**data, 'revision': 3}, tab='tab')
        self.assertEqual(session.configuration_values()['row_col'], '3,4')

    def test_restore_receipt_only_confirms_the_completed_operation_for_its_tab(self):
        from unittest.mock import patch

        session = self.session
        query = dict(action='restore-status', revision=2)
        self.assertEqual(session.configuration(query, tab='first'), {'applied': False})
        restored = session.configuration(dict(action='reset', revision=2), tab='first')
        with patch.object(session, '_restore_configuration') as restore, \
                patch.object(session, 'persist') as persist:
            self.assertEqual(session.configuration(query, tab='first'),
                             {'applied': True, 'configuration': restored})
            self.assertEqual(session.configuration(query, tab='other'), {'applied': False})
            self.assertEqual(session.configuration({**query, 'revision': 3}, tab='first'), {'applied': False})
            restore.assert_not_called()
            persist.assert_not_called()
        session.configuration(dict(action='draft', revision=3, output={'row_col': '3,4'}), tab='first')
        self.assertEqual(session.configuration(query, tab='first'), {'applied': False})
        self.assertEqual(session.configuration({**query, 'revision': 3}, tab='first'), {'applied': False})
        with self.assertRaises(ValueError):
            session.configuration(query)
        with self.assertRaises(ValueError):
            session.configuration({**query, 'revision': True}, tab='first')
        with patch.object(session, '_restore_configuration', side_effect=OSError('Cannot read config')):
            with self.assertRaises(OSError):
                session.configuration(dict(action='load', revision=4), tab='first')
        notice = session.action_notice
        self.assertEqual(session.configuration({**query, 'revision': 4}, tab='first'), {'applied': False})
        self.assertIs(session.action_notice, notice, 'Readback must preserve the original failure notice')

    def test_preferences_verification_is_read_only_and_uses_shared_normalization(self):
        from unittest.mock import patch

        session = self.session
        field = next(iter(session.exif))
        wanted = dict(hotkeys={'next_img': 'CTRL+J'}, exif_display={field: not session.exif[field]})
        with patch.object(session, 'persist') as persist:
            before = session.exif_configuration()
            self.assertFalse(session.preferences({'verify': wanted})['matches'])
            self.assertEqual(session.exif_configuration(), before)
            persist.assert_not_called()
            session.preferences(wanted)
            self.assertEqual(persist.call_count, 1)
            self.assertTrue(session.preferences({'verify': wanted})['matches'])
            self.assertEqual(persist.call_count, 1)
            duplicate = dict(hotkeys={'next_img': session.default_hotkeys['last_img']})
            with self.assertRaisesRegex(ValueError, 'Invalid shortcut'):
                session.preferences(duplicate)
            with self.assertRaisesRegex(ValueError, 'Invalid shortcut'):
                session.preferences({'verify': duplicate})
            self.assertTrue(session.preferences({'verify': wanted})['matches'])
            self.assertEqual(persist.call_count, 1)
            for invalid in ({'verify': [],}, {'verify': wanted, 'hotkeys': {}},
                            {'verify': {'exif_display': {field: 'yes'}}}):
                with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                    session.preferences(invalid)
            self.assertEqual(persist.call_count, 1)

    def test_failed_latest_draft_blocks_older_writes_but_can_be_retried(self):
        import json
        from contextlib import closing
        from unittest.mock import patch
        from mulimgviewer.src.config_values import ConfigurationStore

        config = self.session.root / 'session.json'
        with closing(BrowserSession(config)) as session:
            earlier = dict(action='draft', revision=1, output={'show_scale': '0.5,0.5'})
            latest = dict(action='draft', revision=2, output={'show_scale': '0.7,0.7'})
            with patch.object(ConfigurationStore, 'save', side_effect=OSError('temporarily unavailable')):
                with self.assertRaises(OSError):
                    session.configuration(latest, tab='editor')
            session.configuration(earlier, tab='editor')
            self.assertEqual(session.configuration_values()['show_scale'], '0.7,0.7')
            session.configuration(latest, tab='editor')
            saved = json.loads(config.read_text(encoding='utf-8'))
            self.assertEqual(saved['output']['show_scale'], '0.7,0.7')

    def test_browser_reports_background_release_check_without_blocking_state(self):
        import json
        from threading import Event
        from time import monotonic, sleep
        from unittest.mock import patch
        from urllib.request import Request, ProxyHandler, build_opener
        from mulimgviewer import __version__
        from mulimgviewer.browser import app

        release = Event()

        def latest(version):
            if not release.wait(5):
                raise TimeoutError('Release check blocked the viewer')
            return 'v99.0.0'

        with patch.object(app, 'latest_release_tag', side_effect=latest) as check, patch('webbrowser.open'):
            server = app.start(self.session, check_updates=True)
            try:
                client = build_opener(ProxyHandler({}))
                request = Request(f'http://{server.address}/state', headers={'X-Viewer': '1'})

                def available_update():
                    with client.open(request, timeout=3) as response:
                        return json.load(response)['available_update']

                self.assertIsNone(available_update())
                release.set()
                deadline = monotonic() + 5
                version = available_update()
                while version is None and monotonic() < deadline:
                    sleep(.01)
                    version = available_update()
                self.assertEqual(version, 'v99.0.0')
                check.assert_called_once_with(__version__)
            finally:
                release.set()
                server.shutdown()
                server.server_close()

    def test_startup_image_file_and_later_open_publish_source_revisions(self):
        from threading import Event
        from unittest.mock import patch
        from urllib.request import Request, ProxyHandler, build_opener
        import json
        import time
        from mulimgviewer.browser.app import start

        folder = ASSETS / 'images/source_001'
        image_path = next(folder.glob('*.png'))
        release = Event()
        prepare = self.session._prepare_input

        def wait_for_frontend(*args, **kwargs):
            if not release.wait(6):
                raise TimeoutError('Startup controls were not read')
            return prepare(*args, **kwargs)

        self.session.options.update(choice_input_mode=2, video_mode=True)
        with patch('webbrowser.open'), patch.object(self.session, '_prepare_input', wait_for_frontend):
            server = start(self.session, input_path=str(image_path))
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client = build_opener(ProxyHandler({}))
        origin = 'http://' + server.address
        headers = {'Origin': origin, 'X-Viewer': '1', 'Content-Type': 'application/json'}

        def request(path, data=None):
            body = None if data is None else json.dumps(data).encode()
            with client.open(Request(origin + path, data=body, headers=headers), timeout=5) as reply:
                return json.loads(reply.read() or 'null')

        try:
            fields = {field['name']: field['value'] for field in request('/settings')}
            self.assertEqual((fields['choice_input_mode'], fields['video_mode']), (2, True))
            self.assertTrue(request('/state')['startup_pending'])
        finally:
            release.set()
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            state = request('/state')
            if state['revision'] and not state['startup_pending']:
                break
            time.sleep(.02)
        self.assertEqual(state['startup_controls'], {'choice_input_mode': 0, 'video_mode': False})
        self.assertEqual(state['mode'], 'Image')
        self.assertTrue(state['revision'])
        self.assertEqual(state['input_revision'], 1)
        self.assertIn(str(folder), state['status_fields'][2][0])
        request('/command', {'action': 'seek', 'page': 2})
        self.assertEqual(request('/state')['input_revision'], 1)
        request('/command', {'action': 'open', 'paths': [str(folder)], 'settings': {}})
        replaced = request('/state')
        self.assertEqual(replaced['input_revision'], 2)
        self.assertNotIn('startup_controls', replaced)

    def test_failed_startup_leaves_the_saved_input_controls(self):
        import json
        from threading import Event
        from time import monotonic, sleep
        from unittest.mock import patch
        from urllib.request import Request, ProxyHandler, build_opener
        from mulimgviewer.browser.app import start

        release = Event()
        self.addCleanup(release.set)
        prepare = self.session._prepare_input

        def delayed_input(*args, **kwargs):
            if not release.wait(5):
                raise TimeoutError('Startup controls were not read')
            return prepare(*args, **kwargs)

        self.session.options.update(choice_input_mode=2, video_mode=True)
        with patch('webbrowser.open'), patch.object(self.session, '_prepare_input', delayed_input):
            server = start(self.session, input_path=self.session.root / 'missing')
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client = build_opener(ProxyHandler({}))
        origin = 'http://' + server.address

        def read(path):
            with client.open(Request(origin + path, headers={'X-Viewer': '1'}), timeout=5) as reply:
                return json.load(reply)

        try:
            self.assertTrue(read('/state')['startup_pending'])
            fields = {field['name']: field['value'] for field in read('/settings')}
            self.assertEqual((fields['choice_input_mode'], fields['video_mode']), (2, True))
        finally:
            release.set()
        deadline = monotonic() + 5
        state = read('/state')
        while state['startup_pending'] and monotonic() < deadline:
            sleep(.02)
            state = read('/state')
        self.assertFalse(state['startup_pending'])
        self.assertNotIn('startup_controls', state)
        self.assertEqual(self.session.input_feedback[0], 'Input error')
        fields = {field['name']: field['value'] for field in read('/settings')}
        self.assertEqual((fields['choice_input_mode'], fields['video_mode']), (2, True))

    def test_transparent_canvas_pixel_does_not_round_rgb_channels(self):
        import json
        from unittest.mock import patch
        from urllib.error import HTTPError
        from urllib.request import Request, ProxyHandler, build_opener
        from mulimgviewer.browser.app import start

        source = self.session.root / 'transparent'
        source.mkdir()
        with Image.new('RGBA', (64, 48), (20, 96, 196, 8)) as image:
            image.save(source / '01.png')
        settings = self.session.configure({'cache_save_format': 1, 'title_show': False, 'row_col': '1,1',
                                           'show_scale': '1,1', 'gap': '0,0,0,0,0,0,0,0,0,0',
                                           'background_slider': 0, 'colourPicker_gap': [0, 0, 0, 0]})
        self.session.load([str(source)], settings)
        revision = self.session.revision
        with patch('webbrowser.open'):
            server = start(self.session)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client = build_opener(ProxyHandler({}))
        origin = 'http://' + server.address

        def pixel(path):
            with client.open(Request(origin + path, headers={'X-Viewer': '1'}), timeout=3) as response:
                return json.load(response)

        self.assertEqual(pixel(f'/pixel/{revision}/10/10'), [20, 96, 196, 8])
        with self.assertRaises(HTTPError) as replaced:
            pixel(f'/pixel/{revision - 1}/10/10')
        self.assertEqual(replaced.exception.code, 404)
        with self.assertRaises(HTTPError) as invalid:
            pixel(f'/pixel/{revision}/-1/10')
        self.assertEqual(invalid.exception.code, 400)

    def test_opaque_canvas_pixel_reads_the_published_jpeg_without_eager_decode(self):
        import json
        from unittest.mock import patch
        from urllib.request import Request, ProxyHandler, build_opener
        from mulimgviewer.browser.app import start

        source = self.session.root / 'opaque'
        source.mkdir()
        with Image.new('RGB', (64, 48), (20, 96, 196)) as image:
            image.save(source / '01.png')
        settings = self.session.configure({'cache_save_format': 0, 'title_show': False, 'row_col': '1,1',
                                           'show_scale': '1,1', 'gap': '0,0,0,0,0,0,0,0,0,0'})
        self.session.load([str(source)], settings)
        self.assertIsNone(self.session._canvas_tiles.image)
        with Image.open(self.session.frame) as published:
            self.assertEqual(published.mode, 'RGB')
            expected = [*published.getpixel((10, 10)), 255]

        with patch('webbrowser.open'):
            server = start(self.session)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client = build_opener(ProxyHandler({}))
        url = f'http://{server.address}/pixel/{self.session.revision}/10/10'
        with client.open(Request(url, headers={'X-Viewer': '1'}), timeout=3) as response:
            self.assertEqual(json.load(response), expected)

    def test_large_browser_canvas_serves_exact_edge_tiles_and_retires_old_pages(self):
        from io import BytesIO
        import json
        import time
        from unittest.mock import patch
        from urllib.error import HTTPError
        from urllib.request import Request, ProxyHandler, build_opener
        from mulimgviewer.browser.app import start

        session = self.session
        folder = session.root / 'wide-input'
        folder.mkdir()
        with Image.new('RGBA', (9000, 520), (20, 30, 40, 255)) as image:
            image.paste((60, 70, 80, 120), (8704, 512, 9000, 520))
            image.save(folder / '01.png')
        with Image.new('RGB', (32, 24), 'blue') as image:
            image.save(folder / '02.png')
        session.handle({'action': 'open', 'paths': [str(folder)], 'settings': {
            'row_col': '1,1', 'choice_input_mode': 0, 'title_show': False,
            'show_scale': '1,1', 'cache_save_format': 1,
        }})
        with patch('webbrowser.open'):
            server = start(session)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        origin = 'http://' + server.address
        headers = {'Origin': origin, 'X-Viewer': '1', 'Content-Type': 'application/json'}
        client = build_opener(ProxyHandler({}))

        def request(path, data=None):
            body = None if data is None else json.dumps(data).encode()
            with client.open(Request(origin + path, body, headers), timeout=5) as reply:
                return reply.read()

        state = json.loads(request('/state'))
        canvas = state['canvas']
        self.assertEqual(canvas, {'width': 9000, 'height': 520, 'step': 512})
        endpoint = f"/tile/{state['revision']}"
        with patch.object(session, '_pin_tile_source', wraps=session._pin_tile_source) as prepare:
            with Image.open(BytesIO(request(endpoint + '/0/0'))) as first:
                self.assertEqual(first.size, (512, 512))
            with Image.open(BytesIO(request(endpoint + '/8704/512'))) as edge, Image.open(session.frame) as full:
                self.assertEqual(edge.size, (296, 8))
                with full.crop((8704, 512, 9000, 520)) as expected:
                    self.assertEqual(edge.convert('RGBA').tobytes(), expected.convert('RGBA').tobytes())
            self.assertEqual(prepare.call_count, 1)
        with self.assertRaises(HTTPError) as invalid:
            request(endpoint + '/9000/0')
        self.assertEqual(invalid.exception.code, 400)
        request('/command', {'action': 'next'})
        deadline = time.monotonic() + 5
        while time.monotonic() < deadline:
            next_state = json.loads(request('/state'))
            if next_state['revision'] not in (0, state['revision']):
                break
            time.sleep(.02)
        self.assertNotEqual(next_state['revision'], state['revision'])
        self.assertIsNone(next_state['canvas'])
        self.assertIsNone(session._canvas_tiles.image)
        with self.assertRaises(HTTPError) as stale:
            request(endpoint + '/0/0')
        self.assertEqual(stale.exception.code, 404)

    def _waiting_state_client(self):
        import json
        from unittest.mock import patch
        from urllib.request import Request, ProxyHandler, build_opener
        from mulimgviewer.browser.app import start

        with patch('webbrowser.open'):
            server = start(self.session)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client = build_opener(ProxyHandler({}))

        def read(revision, *, frame=False):
            headers = {'X-Viewer': '1', 'X-Wait-Frame': '1', 'X-Presented': revision, 'X-Display-Seconds': '.012'}
            if frame:
                headers['X-Viewer-Frame'] = "1"
            request = Request('http://' + server.address + '/state', headers=headers)
            with client.open(request, timeout=5) as response:
                if response.headers.get('X-Viewer-State'):
                    return json.loads(response.headers['X-Viewer-State']), response.read(), response.headers.get_content_type()
                return json.load(response)

        return server.RequestHandlerClass, read

    def test_http_opt_in_video_state_streams_exact_frame_and_keeps_json_fallback(self):
        from unittest.mock import patch
        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS / 'images')], settings={'choice_input_mode': 1}))
        handler, read = self._waiting_state_client()
        state = dict(mode='Video', playing=True, revision=session.revision, awaiting_presentation=True,
                     title='\u9875\r\n\u9762')
        with patch.object(handler, 'playback_state', side_effect=lambda *args: state.copy()):
            ordinary = read('0')
            meta, data, kind = read('0', frame=True)
            self.assertEqual(meta, ordinary)
            self.assertEqual(data, session.frame.read_bytes())
            self.assertEqual(kind, 'image/png' if session.frame.suffix.lower() == '.png' else 'image/jpeg')
            self.assertEqual(read(str(session.revision), frame=True), ordinary)
            for change in (dict(mode='Image'), dict(playing=False), dict(canvas={'width': 1}),
                           dict(title='x' * 4096), dict(awaiting_presentation=False),
                           dict(revision=session.revision + 1)):
                with self.subTest(key=next(iter(change))), patch.dict(state, change):
                    self.assertEqual(read('0', frame=True), read('0'))

    def test_http_deadline_and_frame_notice_build_only_the_final_presentation(self):
        from unittest.mock import call, patch

        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS / 'images')], settings={'choice_input_mode': 1}))
        revision = str(session.revision)
        handler, read = self._waiting_state_client()
        session.playing = True

        def tick():
            if session.waiting_for_page:
                session.waiting_for_page = session.playing = False
            elif timer.called:
                session.waiting_for_page = True
                # Completion between the readiness check and Event.wait must be observed.
                session.image_notice.set()

        with patch.object(handler, 'wait_until_playback_deadline', return_value=True) as timer, \
                patch.object(session, 'playback_delay', return_value=.014), \
                patch.object(session, 'collect_frame'), \
                patch.object(session, 'tick', side_effect=tick), \
                patch.object(session, 'poll_playback', wraps=session.poll_playback) as poll, \
                patch.object(session, 'presentation_snapshot', wraps=session.presentation_snapshot) as snapshot:
            state = read(revision)
        timer.assert_called_once_with(.014)
        snapshot.assert_called_once()
        self.assertEqual(poll.call_args_list, [call(revision, display_seconds=value) for value in (.012, None, None)])
        self.assertFalse(state['waiting'] or state['playing'] or state['awaiting_presentation'])
        self.assertNotIn('grid_origins', state)
        with patch.object(handler, 'wait_until_playback_deadline') as timer:
            self.assertIn('grid_origins', read('0'))
        timer.assert_not_called()

    def test_http_unavailable_deadline_keeps_the_browser_timer_and_single_acknowledgement(self):
        from unittest.mock import patch

        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS / 'images')], settings={'choice_input_mode': 1}))
        revision = str(session.revision)
        handler, read = self._waiting_state_client()
        session.playing = True
        with patch.object(handler, 'wait_until_playback_deadline', return_value=False) as timer, \
                patch.object(session, 'playback_delay', return_value=.015), \
                patch.object(session, 'poll_playback', wraps=session.poll_playback) as poll:
            state = read(revision)
        timer.assert_called_once_with(.015)
        poll.assert_called_once_with(revision, display_seconds=.012)
        self.assertEqual(state['wait'], .015)
        self.assertTrue(state['playing'])
        self.assertFalse(state['awaiting_presentation'])

    def test_http_notice_timeout_reports_cancellation_without_replaying_acknowledgement(self):
        from unittest.mock import patch

        session = self.session
        _, read = self._waiting_state_client()
        session.cfg.video_mode = True
        session.waiting_for_page = True

        def cancel_while_waiting(timeout):
            session.waiting_for_page = False
            return False

        with patch.object(session, 'poll_playback') as poll, \
                patch.object(session.video_notice, 'wait', side_effect=cancel_while_waiting) as wait, \
                patch.object(session, 'presentation_snapshot', wraps=session.presentation_snapshot) as snapshot:
            state = read('0')
        wait.assert_called_once_with(.040)
        poll.assert_called_once_with('0', display_seconds=.012)
        snapshot.assert_called_once()
        self.assertFalse(state['waiting'])

    def test_http_remains_interactive_and_only_publishes_last_requested_page(self):
        import json
        import time
        from unittest.mock import patch
        from urllib.request import Request, ProxyHandler, build_opener
        from mulimgviewer.browser.app import start

        session = self.session
        with patch('webbrowser.open'):
            server = start(session)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        origin = 'http://' + server.address
        headers = {'Origin': origin, 'X-Viewer': '1', 'Content-Type': 'application/json'}
        client = build_opener(ProxyHandler({}))

        def request(path, data=None):
            payload = None if data is None else json.dumps(data).encode()
            with client.open(Request(origin + path, payload, headers), timeout=5) as response:
                return response.read()

        for video, folder in ((False, 'images'), (True, 'videos')):
            with self.subTest(video=video):
                with patch.object(session, 'ready_frame', return_value=None):
                    request('/command', dict(action='open', paths=[str(ASSETS / folder)],
                        settings=dict(video_mode=video, choice_input_mode=1, row_col='1,2')))
                    request('/command', dict(action='seek', page=2))
                    request('/command', dict(action='refresh', page=3, settings={'show_scale': '1,1'}))
                    pending = json.loads(request('/state'))
                    self.assertEqual((pending['page'], pending['revision']), (3, 0))
                    self.assertTrue(session.waiting_for_page)
                    self.assertTrue(request('/power-tooltip'))
                    request('/command', dict(action='pause'))
                deadline = time.monotonic() + 15
                while time.monotonic() < deadline:
                    state = json.loads(request('/state'))
                    if state['revision']:
                        break
                    time.sleep(.01)
                self.assertFalse(session.waiting_for_page)
                self.assertEqual(state['page'], 3)
                self.assertEqual(session.cfg.batch_idx, 2)
                self.assertTrue(request('/frame/' + str(state['revision'])))

    def test_http_video_refresh_keeps_state_and_frame_readable_during_probe(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from time import monotonic, sleep
        from unittest.mock import patch
        from urllib.error import HTTPError
        from urllib.request import Request, ProxyHandler, build_opener
        from mulimgviewer.browser.app import start
        import json

        session = self.session
        folder = session.root / 'videos-under-refresh'
        folder.mkdir()
        source = ASSETS / 'videos' / 'source_001.mp4'
        shutil.copyfile(source, folder / '01.mp4')
        with patch('webbrowser.open'):
            server = start(session)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        origin = 'http://' + server.address
        headers = {'Origin': origin, 'X-Viewer': '1', 'Content-Type': 'application/json'}

        def request(route, data=None):
            payload = None if data is None else json.dumps(data).encode()
            with build_opener(ProxyHandler({})).open(Request(origin + route, payload, headers), timeout=5) as response:
                return response.read()

        def painted(after):
            limit = monotonic() + 10
            while monotonic() < limit:
                state = json.loads(request('/state'))
                if state['revision'] > after and not state['waiting']:
                    return state
                sleep(.02)
            self.fail('Video frame not published')

        request('/command', dict(action='open', paths=[str(folder)],
                                 settings={'choice_input_mode': 1, 'video_mode': True, 'row_col': '1,2'}))
        before = painted(0)
        first_frame = '/frame/' + str(before['revision'])
        original = request(first_frame)
        pipeline = session.video_pipeline
        shutil.copyfile(source, folder / '02.mp4')
        entered, release = Event(), Event()
        prepare = session._prepare_input

        def delayed_probe(*args, **kwargs):
            entered.set()
            if not release.wait(10):
                raise RuntimeError('Timed out waiting for test release')
            return prepare(*args, **kwargs)

        with patch.object(session, '_prepare_input', side_effect=delayed_probe), ThreadPoolExecutor(1) as caller:
            result = caller.submit(request, '/command', {'action': 'refresh', 'page': 2, 'settings': {}})
            try:
                self.assertTrue(entered.wait(2))
                active = json.loads(request('/state'))
                self.assertEqual(active['revision'], before['revision'])
                self.assertIn('Loading', active['status_fields'][0][0])
                self.assertEqual(request(first_frame), original)
                self.assertTrue(request('/power-tooltip'))
                request('/configuration', dict(action='draft', output={'show_scale': '0.37,0.37'}))
            finally:
                release.set()
            self.assertEqual(json.loads(result.result(5))['page'], 2)
        self.assertNotEqual(session.options['show_scale'], '0.37,0.37')
        self.assertEqual(session.configuration_values()['show_scale'], '0.37,0.37')
        after = painted(before['revision'])
        self.assertEqual(after['page'], 2)
        self.assertIsNot(session.video_pipeline, pipeline)
        self.assertEqual(len(session.cfg.real_video_path), 2)

        pipeline = session.video_pipeline
        request('/command', dict(action='refresh', page=1, settings={'skip_frames': '1'}))
        after = painted(after['revision'])
        self.assertIs(session.video_pipeline, pipeline)
        self.assertEqual(session.cfg.skip_frames, 1)
        self.assertEqual(after['page'], 1)
        self.assertFalse(session._display_error)
        self.assertNotIn('Video pipeline failed', session.cfg.video_last_message or '')
        frame = session.frame
        with patch.object(session, 'video_source_paths', return_value=[]):
            with self.assertRaises(HTTPError) as failed:
                request('/command', {'action': 'refresh', 'settings': {}})
            self.assertEqual(failed.exception.code, 400)
        state = json.loads(request('/state'))
        self.assertEqual(state['revision'], after['revision'])
        self.assertIs(session.frame, frame)
        self.assertIs(session.video_pipeline, pipeline)
        self.assertIn('No supported video files', state['status_fields'][2][0])

    def test_http_state_accessible_during_video_source_probe(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from unittest.mock import patch
        from urllib.request import Request, ProxyHandler, build_opener
        import json
        from mulimgviewer.browser.app import start

        with patch('webbrowser.open'):
            server = start(self.session)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        origin = 'http://' + server.address
        headers = {'Origin': origin, 'X-Viewer': '1', 'Content-Type': 'application/json'}

        def request(route, data=None, *, timeout=5):
            body = None if data is None else json.dumps(data).encode()
            client = build_opener(ProxyHandler({}))
            with client.open(Request(origin + route, body, headers), timeout=timeout) as response:
                return response.read()

        probing, release = Event(), Event()
        prepare = self.session._prepare_input

        def delayed_prepare(*args):
            probing.set()
            if not release.wait(10):
                raise RuntimeError('Timed out waiting for probe test')
            return prepare(*args)

        with ThreadPoolExecutor(max_workers=1) as executor, patch.object(
            self.session, '_prepare_input', side_effect=delayed_prepare
        ):
            task = executor.submit(request, '/command', dict(
                action='open', paths=[str(ASSETS / 'videos')],
                settings=dict(video_mode=True, choice_input_mode=1, row_col='-1,-1')), timeout=15)
            try:
                self.assertTrue(probing.wait(3))
                state = json.loads(request('/state'))
                self.assertEqual((state['page'], state['total']), (1, 0))
                self.assertEqual(state['status_fields'][0][0], 'Video | Loading')
                self.assertIn('Parallel auto | Loading videos', state['status_fields'][2][0])
                request('/configuration', dict(action='draft', output={'row_col': '3,4'}))
            finally:
                release.set()
            resolved = json.loads(task.result(timeout=15))
        self.assertEqual(resolved['row_col'], self.session.resolved_grid_setting('-1,-1'))
        self.assertEqual(self.session.options['row_col'], '-1,-1')
        self.assertEqual(self.session.configuration_values()['row_col'], '3,4')
        self.assertNotEqual(resolved['row_col'], '-1,-1')
        self.assertGreater(json.loads(request('/state'))['total'], 0)

    def test_http_state_stays_available_while_retiring_previous_video(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from unittest.mock import patch
        from urllib.request import Request, ProxyHandler, build_opener
        import json
        from mulimgviewer.browser.app import start

        session = self.session
        options = dict(video_mode=True, choice_input_mode=1, row_col='1,2')
        path = str(ASSETS / 'videos')
        session.load([path], session.configure(options))
        previous = session.video_pipeline
        previous_frame = session.frame
        with patch('webbrowser.open'):
            server = start(session)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        origin = 'http://' + server.address
        headers = {'Origin': origin, 'X-Viewer': '1', 'Content-Type': 'application/json'}

        def request(route, data=None):
            body = None if data is None else json.dumps(data).encode()
            client = build_opener(ProxyHandler({}))
            with client.open(Request(origin + route, body, headers), timeout=5) as response:
                return response.read()

        retiring, release = Event(), Event()
        shutdown = previous.shutdown

        def delayed_shutdown(*args, **kwargs):
            retiring.set()
            if not release.wait(10):
                raise RuntimeError('Timed out waiting for retirement test')
            return shutdown(*args, **kwargs)

        with ThreadPoolExecutor(max_workers=1) as executor, patch.object(
            previous, 'shutdown', side_effect=delayed_shutdown
        ):
            task = executor.submit(request, '/command', dict(action='open', paths=[path], settings=options))
            try:
                self.assertTrue(retiring.wait(4))
                state = json.loads(request('/state'))
                self.assertGreater(state['revision'], 0)
                self.assertEqual(session.frame, previous_frame)
            finally:
                release.set()
            task.result(timeout=10)
        self.assertIsNot(session.video_pipeline, previous)

    def test_preferred_media_preserves_loaded_page_and_matches_status(self):
        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS / 'images')], settings={
            'choice_input_mode': 1, 'row_col': '1,2',
        }))
        revision = session.revision
        session.handle(dict(action='video-mode', enabled=True))
        state, _ = session.snapshot()
        self.assertEqual(state['mode'], 'Image')
        self.assertEqual(state['revision'], revision)
        self.assertIn('select a video input', state['status_fields'][2][0])
        session.handle(dict(action='next'))
        self.assertEqual(session.snapshot()[0]['page'], 2)
        session.handle(dict(action='video-mode', enabled=False))
        self.assertEqual(session.input_mode_prompt(), '')

    def test_browser_rejects_conflicting_hotkey_aliases_and_preserves_existing_bindings(self):
        session = self.session
        result = session.preferences({'hotkeys': {'next_img': 'Control+J'}})
        self.assertEqual(result['edit_menu']['menu_next']['key'], 'J')
        self.assertEqual(result['edit_menu']['menu_next']['modifiers'], ('CTRL',))
        with self.assertRaisesRegex(ValueError, 'Invalid shortcut'):
            session.preferences({'hotkeys': {'last_img': 'CTRL+J'}})
        self.assertEqual(session.preferences({})['hotkeys'], result['hotkeys'])

    def test_backend_works_without_wx_or_http(self):
        script = """
from contextlib import closing
from pathlib import Path
import sys

sys.path.insert(0, sys.argv[1])
sys.modules['wx'] = None
from mulimgviewer.src.viewer_backend import ViewerBackend

assets = Path(sys.argv[2])
with closing(ViewerBackend.open_session()) as session:
    for video in (False, True):
        folder = assets / ('videos' if video else 'images')
        settings = session.configure(dict(video_mode=video, choice_input_mode=1, row_col='1,2'))
        first = session.load([str(folder)], settings)
        assert first.batch == 0 and Path(first.path).is_file()
        assert session.advance(1)
        assert session.manager.action_count == 1 and session.index({})['total'] > 1
assert 'mulimgviewer.browser.browser_controls' not in sys.modules
assert 'mulimgviewer.desktop.ui.main' not in sys.modules
"""
        subprocess.run([sys.executable, '-c', script, str(ASSETS.parents[1] / 'src'),
                        str(ASSETS)], check=True, timeout=90)

    def test_all_source_modes_without_desktop_window(self):
        session = self.session
        for video in (False, True):
            parent = ASSETS / ('videos' if video else 'images')
            sources = sorted(parent.glob('*.mp4') if video else parent.iterdir())
            listing = ASSETS / 'lists' / ('videos.txt' if video else 'images.txt')
            for mode, paths in enumerate(([sources[0]],[parent],sources,[listing])):
                with self.subTest(video=video,mode=mode):
                    session.handle(dict(action='open', paths=list(map(str,paths)),
                        settings=dict(video_mode=video,choice_input_mode=mode,row_col='1,2',cache_save_format=1,
                                      title_show=False,row_col_img_unit='1,1',gap='0,0,0,0,0,0,0,0',img_resolution='64,48')))
                    state, path = session.snapshot()
                    self.assertGreaterEqual(state['total'],1)
                    bar = state['status_fields']
                    self.assertEqual(len(bar),4)
                    self.assertIn('Frame 1/' if video else 'Image 1/',bar[1][0])
                    self.assertIn('Video 1/' if video else 'Folder 1/',bar[1][0])
                    if video:self.assertIn('00:00:00.000',bar[2][0])
                    if mode == 3:
                        self.assertIn('Image/Video File List', bar[2][0])
                        self.assertEqual(session.index({})['summary']['input'], 'Image/Video File List')

                    with Image.open(path) as frame:
                        with expected_pair(1,0,1 if mode==0 else 2,1 if mode==0 else 0) as expected:
                            self.assertEqual(frame.size,expected.size)
                            self.assertEqual(frame.convert('RGB').tobytes(),expected.tobytes())
                    self.assertIsNone(wx.GetApp())
                    self.assertTrue(session.index({})['rows'])

    def test_browser_form_loads_without_access_to_desktop_files(self):
        from unittest.mock import patch
        from mulimgviewer.browser.browser_controls import _browser_form

        open_file = Path.open

        def without_desktop(path, *args, **kwargs):
            if 'desktop' in path.parts:
                raise FileNotFoundError(path)
            return open_file(path, *args, **kwargs)

        _browser_form.cache_clear()
        with patch.object(Path, 'open', without_desktop):
            form = self.session.form_layout()
            self.assertTrue(form['panes'])
            self.assertTrue(form['menus'])
            self.assertTrue(form['about']['links'])
            self.assertIn('power_mode', {field['name'] for field in self.session.fields()})

    def test_browser_uses_shared_form_controls_and_local_locations(self):
        session = self.session
        fields = {f['name'] for f in session.fields()}
        self.assertEqual(fields, set(session.defaults))
        layout = session.form_layout()
        self.assertEqual([menu['label'] for menu in layout['menus']], ['File', 'Edit', 'Help'])
        self.assertEqual(len(layout['panes']), 9)
        from mulimgviewer.src.config_values import FIT_WINDOW_MINIMUM
        self.assertEqual(layout['fit_window_minimum'], FIT_WINDOW_MINIMUM)
        self.assertEqual(layout['viewport_steps'], {
            'normal': 5, 'accelerated': 25,
            'vertical_wheel': {'normal': 40, 'accelerated': 100},
        })
        shortcuts = layout['menu_shortcuts']
        self.assertEqual(shortcuts['menu_open_manual'], {'modifiers': ('CTRL',), 'key': 'M'})
        self.assertEqual(shortcuts['index_table'], {'modifiers': (), 'key': 'F2'})
        self.assertNotIn('menu_save', shortcuts)  # Customizable shortcuts use the preferences table.

        def controls(node):
            yield node['name']
            for child in node['children']:
                yield from controls(child)

        sidebar = [key for pane in layout['panes'] for key in controls(pane['content'])]
        for key in fields - {'choice_input_mode'}:
            self.assertEqual(sidebar.count(key), 1, key)
        listing = session.files({'path': str(ASSETS / 'images')})
        self.assertIn(str(Path.cwd()), listing['locations'])
        source = next(entry for entry in listing['entries'] if entry['name'] == 'source_001')
        self.assertTrue(source['directory'])
        children = session.files({'path': source['path']})
        self.assertEqual(children['parent'], listing['path'])
        self.assertTrue(any(not entry['directory'] for entry in children['entries']))

    def test_help_and_language_survive_a_new_session(self):
        from mulimgviewer import __version__
        from mulimgviewer.src.languages import LANGUAGE_INFO

        about = self.session.form_layout()['about']
        self.assertEqual(dict(about['details'])['Version'], __version__)
        self.assertEqual([link['label'] for link in about['links']],
                         ['GitHub', 'License', 'Releases', 'Documentation'])
        self.session.config_path = self.session.root / 'settings.json'
        changed = self.session.translations('zh_CN')
        self.assertEqual(list(changed['languages']), list(LANGUAGE_INFO))
        self.assertEqual(len(LANGUAGE_INFO), 15)
        from mulimgviewer.src import localization
        locales = Path(localization.__file__).with_name('locales')
        self.assertEqual({path.stem for path in locales.glob('*.json')}, set(LANGUAGE_INFO) - {'en'})
        for code in set(LANGUAGE_INFO) - {'en'}:
            translations = self.session.translations(code)
            self.assertIn('Video mode', translations['messages'])
            self.assertIn('Documentation', translations['messages'])
            self.assertEqual(translations['manual'], LANGUAGE_INFO[code][1])
        self.session.translations('zh_CN')
        restored = BrowserSession(self.session.config_path)
        self.addCleanup(restored.close)
        self.assertEqual(restored.translations()['code'], 'zh_CN')

    def test_edit_menu_runtime_labels_and_configured_shortcuts(self):
        session = self.session
        menu = session.preferences({})['edit_menu']
        self.assertEqual(menu['menu_left']['label'], 'Left')
        self.assertEqual(menu['menu_up']['shortcut'], 'Up')
        self.assertEqual(menu['menu_delete_box']['label'], 'Delete box')
        changed = session.preferences({'hotkeys': {'move_left': 'ALT+ARROWLEFT'}})
        self.assertEqual(changed['edit_menu']['menu_left']['shortcut'], 'Alt+Left')
        restored = session.preferences(changed['defaults'])
        self.assertEqual(restored['edit_menu']['menu_left']['shortcut'], 'Left')

    def test_picker_remembers_confirmed_folders_separately_and_sorts_before_paging(self):
        import os

        session = self.session
        folder = session.root / 'selected'
        folder.mkdir()
        (folder / 'subdirectory').mkdir()
        for number in range(205):
            item = folder / f'{number:03}.mp4'
            item.touch()
            os.utime(item, (1700001000 - number, 1700001000 - number))

        picker = {'purpose': 'open', 'mode': 0, 'video': True}
        session.handle({'action': 'remember-picker-directory', 'path': str(folder / '000.mp4'), **picker})
        first = session.files({'picker': picker, 'kind': 'video', 'sort': 'modified-asc'})
        self.assertEqual(first['path'], str(folder))
        self.assertEqual([entry['name'] for entry in first['entries'][:2]], ['subdirectory', '204.mp4'])
        second = session.files({'path': first['path'], 'kind': 'video', 'sort': 'modified-asc', 'offset': 200})
        self.assertEqual([entry['name'] for entry in second['entries']],
                         [f'{i:03}.mp4' for i in range(5, -1, -1)])
        remaining = session.files({'path': first['path'], 'kind': 'video', 'sort': 'modified-asc',
                                   'offset': 200, 'remaining': True})
        self.assertEqual(remaining, second)
        (folder / 'filter-out.txt').touch()
        selection = session.files({'path': first['path'], 'kind': 'video', 'sort': 'modified-asc',
                                   'select_files': True})
        self.assertEqual(selection['paths'], [str(folder / f'{i:03}.mp4') for i in range(204, -1, -1)])
        names = session.files({'picker': picker, 'kind': 'video', 'sort': 'name-desc'})
        self.assertEqual(names['entries'][1]['name'], '204.mp4')
        other_mode = session.files({'picker': {**picker, 'mode': 1}, 'kind': 'folder'})
        self.assertEqual(other_mode['path'], str(Path.home().resolve()))

    def test_picker_resolves_typed_files_and_filters_before_paging(self):
        base = self.session.root / 'data with spaces'
        base.mkdir()
        for index in range(205):
            (base / f'{index}.png').touch()
        (base / 'child').mkdir()
        listing = self.session.files(dict(path=str(base), kind='folder'))
        self.assertEqual([entry['name'] for entry in listing['entries']], ['child'])
        self.assertFalse(listing['more'])
        (base / 'movie.MP4').touch()
        (base / 'clips.csv').touch()
        videos = self.session.files(dict(path=str(base), kind='video'))
        self.assertEqual([entry['name'] for entry in videos['entries']], ['child', 'movie.MP4'])
        self.assertFalse(videos['more'])
        lists = self.session.files(dict(path=str(base), kind='list'))
        self.assertEqual([entry['name'] for entry in lists['entries']], ['child', 'clips.csv'])
        typed = self.session.files(dict(path='"0.png"', base=str(base), resolve_only=True))
        self.assertEqual(typed, dict(path=str(base / '0.png'), directory=False))
        self.assertEqual(self.session.files(dict(path='child', base=str(base), resolve_only=True)),
                         dict(path=str(base / 'child'), directory=True))
        with self.assertRaises(FileNotFoundError):
            self.session.files(dict(path='missing', base=str(base), resolve_only=True))

    def test_picker_expands_environment_paths_and_preserves_existing_literal_paths(self):
        import os
        from unittest.mock import patch

        base = self.session.root / 'picker-environment'
        base.mkdir()
        file = base / 'source.json'
        file.touch()
        variable = 'MULIMG_PICKER_TEST_PATH'
        reference = f'%{variable}%' if os.name == 'nt' else '$' + variable
        with patch.dict(os.environ, {variable: str(base)}):
            query = {'base': str(self.session.root)}
            resolved = self.session.files({**query, 'path': f'"{reference}/source.json"', 'resolve_only': True})
            self.assertEqual(resolved, {'path': str(file), 'directory': False})
            picker = {'purpose': 'configuration-import'}
            self.assertEqual(self.session.files({'path': reference, 'picker': picker})['path'], str(base))
            target = self.session.files({**query, 'path': reference, 'save_target': True, 'name': 'new.json'})
            self.assertEqual(target, {'directory': str(base), 'name': 'new.json'})
            target = self.session.files({**query, 'path': str(self.session.root),
                                         'save_target': True, 'name': f'{reference}/new.json'})
            self.assertEqual(target, {'directory': str(base), 'name': 'new.json'})
            literal = self.session.root / reference
            literal.mkdir()
            result = self.session.files({**query, 'path': reference, 'resolve_only': True})
            self.assertEqual(result, {'path': str(literal), 'directory': True})

    def test_picker_orders_numbered_names_consistently_across_pages_and_selection(self):
        base = self.session.root / 'picker-numbered'
        base.mkdir()
        for number in range(1, 222):
            (base / f'frame{number}.mp4').touch()
        for number in (10, 2):
            (base / f'set{number}').mkdir()
        query = {'path': str(base), 'kind': 'video'}
        first = self.session.files(query)
        second = self.session.files({**query, 'offset': 200})
        filenames = [entry['name'] for page in (first, second) for entry in page['entries']]
        expected = [f'frame{number}.mp4' for number in range(1, 222)]
        self.assertEqual(filenames, ['set2', 'set10', *expected])
        self.assertEqual(self.session.files({**query, 'select_files': True})['paths'],
                         [str(base / name) for name in expected])
        self.assertEqual(self.session.files({**query, 'select_files': True, 'sort': 'name-desc'})['paths'],
                         [str(base / name) for name in reversed(expected)])
        match = self.session.files({**query, 'seek': 'prefix', 'prefix': 'frame2',
                                   'after': 'frame20.mp4'})
        self.assertEqual(match['entries'][match['match']]['name'], 'frame21.mp4')

    def test_picker_excludes_hidden_entries_from_listing_search_and_selection(self):
        import os

        base = self.session.root / 'hidden-entries'
        base.mkdir()
        visible = base / 'visible.mp4'
        visible.touch()
        prefix = '' if os.name == 'nt' else '.'
        hidden = base / f'{prefix}hidden.mp4'
        folder = base / f'{prefix}hidden-folder'
        hidden.touch()
        folder.mkdir()
        if os.name == 'nt':
            import ctypes
            import stat

            for path in (hidden, folder):
                attributes = path.stat().st_file_attributes
                self.assertTrue(ctypes.windll.kernel32.SetFileAttributesW(
                    str(path), attributes | stat.FILE_ATTRIBUTE_HIDDEN))
        query = {'path': str(base), 'kind': 'video'}
        self.assertEqual([entry['name'] for entry in self.session.files(query)['entries']], [visible.name])
        self.assertEqual(self.session.files({**query, 'seek': 'prefix', 'prefix': prefix + 'hidden'}),
                         {'match': None})
        self.assertEqual(self.session.files({**query, 'select_files': True}), {'paths': [str(visible)]})
        result = self.session.files({**query, 'path': str(hidden), 'resolve_only': True})
        self.assertEqual(result, {'path': str(hidden), 'directory': False})

    def test_export_picker_filters_and_resolves_full_save_paths(self):
        folder = self.session.root / 'export-picker'
        folder.mkdir()
        child = folder / 'child'
        child.mkdir()
        for name in ('settings.JSON', 'index.XLSX', 'other.txt'):
            (folder / name).touch()
        for kind, name in (('config', 'settings.JSON'), ('workbook', 'index.XLSX')):
            with self.subTest(kind=kind):
                result = self.session.files({'path': str(folder), 'kind': kind})
                self.assertEqual([entry['name'] for entry in result['entries']], ['child', name])
        target = child / 'new.xlsx'
        expected = {'directory': str(child), 'name': target.name}
        self.assertEqual(self.session.files({'path': str(target), 'save_target': True}), expected)
        self.assertEqual(self.session.files({'path': str(folder), 'name': str(target), 'save_target': True}), expected)
        self.assertEqual(self.session.files({'path': str(folder), 'name': 'child/new.xlsx', 'save_target': True}),
                         expected)
        self.assertFalse(target.exists())

    def test_export_picker_treats_an_existing_folder_name_as_navigation(self):
        import os

        folder = self.session.root / 'export-picker'
        folder.mkdir()
        child = folder / 'child'
        child.mkdir()
        for name in (child.name, str(child), child.name + os.sep, '.'):
            with self.subTest(name=name):
                directory = folder if name == '.' else child
                self.assertEqual(self.session.files({'path': str(folder), 'name': name, 'save_target': True}),
                                 {'directory': str(directory), 'name': '', 'navigate': True})
        for fields in ({'path': str(folder), 'name': 'missing' + os.sep},
                       {'path': str(folder / 'missing') + os.sep}):
            with self.subTest(fields=fields), self.assertRaisesRegex(ValueError, 'Choose a folder'):
                self.session.files({**fields, 'save_target': True})

    def test_named_exports_add_only_missing_extensions(self):
        from mulimgviewer.src.config_values import configuration_export_path
        from mulimgviewer.src.index_model import index_export_path

        directory = self.session.root
        for resolve, suffix in ((configuration_export_path, '.json'), (index_export_path, '.xlsx')):
            with self.subTest(suffix=suffix):
                self.assertEqual(resolve(directory, 'result'), directory / ('result' + suffix))
                self.assertEqual(resolve(directory, 'result' + suffix.upper()), directory / ('result' + suffix.upper()))
                for invalid in ('', '.', '..', 'result.', 'result.txt'):
                    with self.assertRaises(ValueError):
                        resolve(directory, invalid)

    def test_export_picker_creates_only_a_new_child_folder(self):
        folder = self.session.root / 'export-picker'
        folder.mkdir()
        result = self.session.files({'path': str(folder), 'create_folder': 'new folder'})
        child = folder / 'new folder'
        self.assertEqual(result, {'path': str(child)})
        self.assertTrue(child.is_dir())
        with self.assertRaisesRegex(ValueError, 'Folder already exists'):
            self.session.files({'path': str(folder), 'create_folder': child.name})
        for name in ('', ' ', '.', '..', '../outside', 'nested/child'):
            with self.subTest(name=name), self.assertRaisesRegex(ValueError, 'Invalid folder name'):
                self.session.files({'path': str(folder), 'create_folder': name})

    def test_picker_searches_descendant_folders_by_name_across_pages(self):
        import os

        root = self.session.root / 'folder-search'
        branch = root / 'branch' / 'deeper'
        branch.mkdir(parents=True)
        for i in range(1, 206):
            (branch / f'Needle{i}').mkdir()
        (root / 'Needle-file.txt').touch()
        (root / 'Needle2').mkdir()
        query = {'path': str(root), 'kind': 'folder', 'folder_search': '  nEeDlE  '}
        first = self.session.files(query)
        last = self.session.files({**query, 'offset': 200})
        self.assertEqual(first['folder_search'], 'nEeDlE')
        self.assertEqual(first['path'], str(root))
        self.assertTrue(first['more'])
        self.assertFalse(last['more'])
        entries = first['entries'] + last['entries']
        names = [item['name'] for item in entries]
        self.assertEqual(len(names), 206)
        self.assertEqual(names[:3], [os.path.join('branch', 'deeper', 'Needle1'), 'Needle2',
                                     os.path.join('branch', 'deeper', 'Needle2')])
        self.assertEqual(entries[-1]['path'], str(branch / 'Needle205'))
        self.assertTrue(all(item['directory'] for item in entries))
        self.assertEqual(self.session.files({**query, 'folder_search': 'no match'})['entries'], [])
        self.assertEqual([row['name'] for row in self.session.files({**query, 'folder_search': ''})['entries']],
                         ['branch', 'Needle2'])
        end = self.session.files({**query, 'seek': 'last'})
        self.assertEqual(end['entries'][end['match']]['path'], str(branch / 'Needle205'))

    def test_picker_search_finds_nested_files_and_respects_the_active_file_type(self):
        root = self.session.root / 'file-search'
        nested = root / 'deep' / 'folder'
        nested.mkdir(parents=True)
        match2 = nested / 'MaTcH2.json'
        match10 = root / 'Match10.json'
        other = nested / 'Match-other.txt'
        for path in (match2, match10, other, nested / 'unrelated.json'):
            path.touch()
        directory = nested / 'Match-folder'
        directory.mkdir()

        query = {'path': str(root), 'kind': 'config', 'name_search': ' MaTcH '}
        result = self.session.files(query)
        self.assertEqual(result['name_search'], 'MaTcH')
        self.assertEqual([(row['path'], row['directory']) for row in result['entries']],
                         [(str(directory), True), (str(match2), False), (str(match10), False)])
        self.assertEqual(self.session.files({**query, 'select_files': True})['paths'],
                         [str(match2), str(match10)])
        self.assertEqual(self.session.files({**query, 'kind': 'all', 'select_files': True})['paths'],
                         [str(match2), str(match10), str(other)])
        self.assertEqual(self.session.files({**query, 'kind': 'folder'})['entries'],
                         [result['entries'][0]])

    def test_picker_folder_search_does_not_traverse_hidden_or_linked_branches(self):
        import os

        root = self.session.root / 'folder-search-hidden'
        root.mkdir()
        hidden = root / ('Hidden' if os.name == 'nt' else '.hidden')
        (hidden / 'Needle-hidden').mkdir(parents=True)
        if os.name == 'nt':
            import ctypes
            import stat

            flags = hidden.stat().st_file_attributes | stat.FILE_ATTRIBUTE_HIDDEN
            self.assertTrue(ctypes.windll.kernel32.SetFileAttributesW(str(hidden), flags))
        outside = self.session.root / 'outside-folder-search'
        (outside / 'Needle-outside').mkdir(parents=True)
        try:
            (root / 'linked').symlink_to(outside, target_is_directory=True)
        except OSError:
            pass
        (root / 'open' / 'Needle-visible').mkdir(parents=True)
        result = self.session.files({'path': str(root), 'kind': 'folder', 'folder_search': 'needle'})
        self.assertEqual([entry['path'] for entry in result['entries']], [str(root / 'open' / 'Needle-visible')])

    def test_picker_keyboard_seek_uses_the_complete_filtered_sort_order(self):
        base = self.session.root / 'picker-seek'
        base.mkdir()
        for index in range(420):
            (base / f'{index:03d}.json').touch()
        (base / '999.txt').touch()
        query = {'path': str(base), 'kind': 'config'}
        last = self.session.files({**query, 'seek': 'last'})
        self.assertEqual((last['offset'], last['previous_offset'], len(last['entries'])), (400, 200, 20))
        self.assertEqual(last['entries'][last['match']]['name'], '419.json')
        self.assertFalse(last['more'])
        match = self.session.files({**query, 'seek': 'prefix', 'prefix': '41', 'after': '419.json'})
        self.assertEqual(match['entries'][match['match']]['name'], '410.json')
        match = self.session.files({**query, 'seek': 'prefix', 'prefix': '41', 'sort': 'name-desc'})
        self.assertEqual(match['entries'][match['match']]['name'], '419.json')
        self.assertEqual(self.session.files({**query, 'seek': 'prefix', 'prefix': '999'}), {'match': None})
        through_match = self.session.files({**query, 'offset': 200, 'remaining': True, 'through': 400})
        self.assertEqual(len(through_match['entries']), 200)
        self.assertTrue(through_match['more'])

    def test_directory_pages_use_one_global_sort(self):
        import os
        from contextlib import nullcontext
        from unittest.mock import patch

        base = self.session.root / 'picker-order'
        base.mkdir()
        for index in range(205):
            (base / f'{index:03d}.png').touch()
        (base / 'zz-folder').mkdir()
        with os.scandir(base) as entries:
            unsorted = sorted(entries, key=lambda entry: entry.name, reverse=True)
        with patch('mulimgviewer.src.utils.os.scandir',
                   side_effect=lambda path: nullcontext(iter(unsorted))):
            first = self.session.files(dict(path=str(base)))
            last = self.session.files(dict(path=str(base), offset=200))
        names = [entry['name'] for page in (first, last) for entry in page['entries']]
        self.assertEqual(names, ['zz-folder', *(f'{index:03d}.png' for index in range(205))])
        self.assertTrue(first['more'])
        self.assertFalse(last['more'])

    def test_pixel_and_file_sessions_own_separate_cache_lifetimes(self):
        from mulimgviewer.src.viewer_session import ViewerSession

        native = ViewerSession(frame_output='pixels')
        web = self.session
        try:
            roots = [native.root, web.root]
            self.assertNotEqual(*roots)
            files = [root / 'frame.png' for root in roots]
            for path in files:
                path.write_bytes(b'frame')
            native.close(wait=False).result(timeout=5)
            self.assertFalse(roots[0].exists())
            self.assertEqual(files[1].read_bytes(), b'frame')
        finally:
            if not native.closed.is_set():
                native.close()
            web.close()
        self.assertFalse(roots[1].exists())

    def test_browser_video_prefetch_expands_after_first_frame_acknowledgement(self):
        import time
        from unittest.mock import patch

        session = self.session
        session.asynchronous = True
        session.handle(dict(action='open', paths=[str(ASSETS / 'videos')], settings={
            'video_mode': True, 'choice_input_mode': 1, 'row_col': '1,2',
        }))
        deadline = time.monotonic() + 12
        while session.frame is None and time.monotonic() < deadline:
            session.video_notice.wait(.05)
            session.video_notice.clear()
            session.collect_frame()
        self.assertIsNotNone(session.frame)
        pipeline = session.video_pipeline
        self.assertIsNone(pipeline._presented_token)
        self.assertEqual(pipeline._stitch_window, (0, 0))
        self.assertTrue(session.snapshot()[0]['awaiting_presentation'])
        session.toggle_playback()
        with patch.object(pipeline.perf_monitor, 'record_display') as record, \
                patch.object(pipeline, '_mark_batch_processed') as processed:
            session.acknowledge_display(str(session.revision - 1), display_seconds=.03)
            self.assertIsNone(pipeline._presented_token)
            session.acknowledge_display(str(session.revision), display_seconds=.01)
            session.acknowledge_display(str(session.revision), display_seconds=.02)
            record.assert_called_once_with(.01)
            processed.assert_called_once()
        self.assertEqual(pipeline._presented_token, pipeline._window_token)
        self.assertFalse(session.snapshot()[0]['awaiting_presentation'])

    def test_window_fit_targets_only_the_refreshed_displayed_page(self):
        from time import monotonic

        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS / 'images')], settings={
            'choice_input_mode': 1, 'row_col': '1,2', 'auto_layout_check': True,
        }))
        self.assertIsNone(session.snapshot()[0]['fit_ticket'])
        session.asynchronous = True
        session.handle(dict(action='refresh', settings={'show_scale': '.5,.5'}))
        self.assertTrue(session.waiting_for_page)
        self.assertIsNone(session.snapshot()[0]['fit_ticket'])
        deadline = monotonic() + 12
        while session.waiting_for_page and monotonic() < deadline:
            session.image_notice.wait(.05)
            session.image_notice.clear()
            session.collect_frame()
        self.assertIsNotNone(session.snapshot()[0]['fit_ticket'])
        session.handle(dict(action='next'))
        self.assertIsNone(session.snapshot()[0]['fit_ticket'])
        session.handle(dict(action='refresh', settings={'auto_layout_check': False}))
        self.assertFalse(session.snapshot()[0]['fit'])

    def test_navigation_without_a_source_does_not_request_an_empty_page(self):
        from unittest.mock import patch

        session = self.session
        with patch.object(session.backend, 'seek', wraps=session.backend.seek) as seek:
            self.assertEqual(session.handle({'action': 'seek', 'page': 50}), {'page': 1})
        seek.assert_not_called()
        self.assertEqual(session.navigation_state(), (1, 0))

    def test_command_and_direct_canvas_edits_agree_while_another_page_is_pending(self):
        session = self.session
        session.load([str(ASSETS / 'images' / 'source_001')], session.options)
        session.waiting_for_page = True
        self.assertEqual(session.handle({'action': 'delete-box'}),
                         session.delete_canvas_boxes().settings())
        self.assertFalse(session.move_canvas_box(1, 0))
        self.assertIsNone(session.handle({'action': 'nudge-box', 'dx': 1, 'dy': 0}))
        session._input_replacing.set()
        try:
            press = dict(action='canvas-press', points=[0, 0], revision=session.revision)
            with self.assertRaisesRegex(ValueError, 'Wait for the requested page'):
                session.handle(press)
            with self.assertRaisesRegex(ValueError, 'Wait for the requested page'):
                session.press_canvas(0, 0, revision=session.revision)
            self.assertEqual(session.handle({'action': 'seek', 'page': 2}), {'page': 1})
        finally:
            session._input_replacing.clear()

    def test_canvas_edits_ignore_blank_margins_and_coordinates_outside_the_page(self):
        from unittest.mock import patch

        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS / 'images')], settings={
            'choice_input_mode': 1, 'row_col': '1,2', 'img_resolution': '64,48',
            'gap': '12,12,12,12,12,12,12,12,12,12', 'title_show': False,
        }))
        width, height = session.canvas_info[0]
        x, y = map(int, session.manager.xy_grid[0])
        cell_width = session.manager.img_resolution_show[0]
        self.assertLess(x + cell_width, session.manager.xy_grid[1][0])
        with patch.object(session, 'commit_canvas_image_edit') as edit:
            for point in ((x + cell_width, y), (width, y), (x, height), (-1, y), (x, -1)):
                self.assertIsNone(session.press_canvas(*point, tool='rotate')['edit'])
            edit.assert_not_called()
            self.assertEqual(session.press_canvas(x, y, tool='flip')['edit'], 'flip')
            edit.assert_called_once()

    def test_canvas_hold_pauses_and_rejects_edits_from_the_previous_page(self):
        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS / 'images')], settings={
            'choice_input_mode': 1, 'row_col': '1,2', 'img_resolution': '64,48',
            'checkBox_auto_draw_color': False,
        }))
        revision = session.revision
        x, y = map(int, session.manager.xy_grid[0])
        start, finish = [x + 3, y + 4], [x + 23, y + 27]
        session.toggle_playback()
        selected = session.handle(dict(action='canvas-press', revision=revision, points=start))
        self.assertTrue(session.playing)
        self.assertEqual(selected['grid'], 0)
        press = session.handle(dict(action='canvas-press', tool='magnifier', revision=revision, points=start))
        self.assertTrue(press['drawing'])
        self.assertFalse(session.playing)
        session.handle(dict(action='canvas-drag', revision=press['revision'],
                            points=start + finish, colour=[0, 123, 200, 255]))
        self.assertEqual(session.box_colours, [(0, 123, 200, 255)])
        self.assertEqual(len(session.boxes), 1)
        boxes = list(session.boxes)
        session.handle(dict(action='canvas-drag', revision=revision, points=start + [19, 22]))
        self.assertEqual(session.boxes, boxes)
        with self.assertRaisesRegex(ValueError, 'page changed'):
            session.handle(dict(action='canvas-press', revision=revision, points=start, tool='rotate'))
        session.toggle_playback()
        context = session.handle(dict(action='canvas-press', revision=session.revision, points=start,
                                      tool='magnifier', context=True, select_box=True))
        self.assertFalse(session.playing)
        self.assertEqual(context['revision'], session.revision)
        self.assertEqual(context['slot'], session.slot)
        self.assertFalse(context['drawing'])
        self.assertTrue(context['can_create_box'])
        self.assertTrue(context['can_edit_box'])
        context = session.handle(dict(action='canvas-press', revision=session.revision, points=[-1, -1],
                                      tool='magnifier', context=True, select_box=True))
        self.assertFalse(context['can_create_box'])
        self.assertFalse(context['can_edit_box'])

    def test_image_edits_commit_to_the_confirmed_source_and_original_format(self):
        from PIL.PngImagePlugin import PngInfo

        session = self.session
        folders = [session.root / label for label in ('A', 'B')]
        files = [folder / 'image.png' for folder in folders]
        for folder in folders:
            folder.mkdir()
        original = Image.new('RGBA', (64, 48), (12, 30, 70, 100))
        original.putpixel((0, 0), (250, 125, 1, 90))
        metadata = PngInfo()
        metadata.add_itxt('Comment', 'source label')
        for path in files:
            original.save(path, pnginfo=metadata)
        unselected = files[1].read_bytes()
        session.handle(dict(action='open', paths=list(map(str, folders)), settings={
            'choice_input_mode': 2, 'row_col': '1,2', 'save_format': 2,
        }))
        revision = session.revision
        first, second = ([int(x) + 3, int(y) + 3] for x, y in session.manager.xy_grid[:2])
        session.toggle_playback()
        edit = session.handle(dict(action='select', revision=revision, points=first, hold=True))
        self.assertFalse(session.playing)
        session.handle(dict(action='select', revision=revision, points=second))
        session.handle(dict(action='rotate', revision=edit['revision'], slot=edit['slot']))
        self.assertEqual(files[1].read_bytes(), unselected)
        with Image.open(files[0]) as rotated:
            self.assertEqual((rotated.size, rotated.format), ((48, 64), 'PNG'))
            self.assertEqual(rotated.getpixel((47, 0)), (250, 125, 1, 90))
            self.assertEqual(rotated.text['Comment'], 'source label')
        with self.assertRaisesRegex(ValueError, 'page changed'):
            session.handle(dict(action='flip', revision=revision, slot=edit['slot']))
        session.handle(dict(action='flip', revision=session.revision, slot=edit['slot']))
        with Image.open(files[0]) as flipped:
            self.assertEqual(flipped.getpixel((0, 0)), (250, 125, 1, 90))
        self.assertEqual(list(folders[0].iterdir()), [files[0]])

    def test_evicted_video_page_is_rebuilt_without_advancing_playback(self):
        from time import monotonic

        session = self.session
        session.asynchronous = True
        session.handle(dict(action='open', paths=[str(ASSETS / 'videos')], settings={
            'video_mode': True, 'choice_input_mode': 1, 'row_col': '1,2',
        }))
        deadline = monotonic() + 12
        while session.ready_frame(0) is None and monotonic() < deadline:
            session.video_notice.wait(.05)
            session.video_notice.clear()
        published = session.ready_frame(0)
        self.assertIsNotNone(published)
        Path(published.path).unlink()
        session.toggle_playback()
        self.assertIsNone(session.collect_frame())
        self.assertTrue(session.playing)
        self.assertTrue(session.waiting_for_page)
        self.assertFalse(session.tick())
        while session.frame is None and monotonic() < deadline:
            session.video_notice.wait(.05)
            session.video_notice.clear()
            session.collect_frame()
        self.assertTrue(session.frame.is_file())
        self.assertEqual(session.snapshot()[0]['page'], 1)

    def test_browser_display_failure_ignores_old_revision_and_retries_current_page(self):
        session = self.session
        session.load([str(ASSETS / 'images/source_001')], session.options)
        revision = session.revision
        session.handle(dict(action='play'))
        session.handle(dict(action='display-failed', revision=revision - 1))
        self.assertTrue(session.playing)
        session.handle(dict(action='display-failed', revision=revision))
        self.assertFalse(session.playing)
        self.assertFalse(session.waiting_for_page)
        self.assertEqual(session.status_fields()[0][0], 'Image | Display error')
        session.handle(dict(action='play'))
        self.assertGreater(session.revision, revision)
        self.assertTrue(session.playing)
        self.assertEqual(session.status_fields()[0][0], 'Image | Playing')

    def test_playback_uses_manual_floor_and_waits_for_the_current_browser_frame(self):
        from unittest.mock import patch

        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS / 'images')], settings={
            'choice_input_mode': 1, 'row_col': '1,2',
        }))
        session.asynchronous = True
        revision = str(session.revision)
        with patch('mulimgviewer.src.viewer_session.presentation_clock', return_value=10.0), \
                patch.object(session.image_pipeline.supply_pacer, 'supply_period', return_value=.1):
            session.handle(dict(action='play', interval='0.5'))
            self.assertFalse(session.tick(now=15))
            session.acknowledge_display(revision)
            self.assertFalse(session.tick(now=10.49))
            self.assertEqual(session.cfg.batch_idx, 0)
            self.assertTrue(session.tick(now=10.5))
            self.assertEqual(session.cfg.batch_idx, 1)
            state, _ = session.snapshot()
            self.assertTrue(state['automatic_page'])
            self.assertEqual((state['page'], state['presented_page']), (2, 1))
            session.acknowledge_display(revision)
            self.assertFalse(session.tick(now=15))
            self.assertEqual(session.handle({'action': 'seek', 'page': 2}), {'page': 2})
            state, _ = session.snapshot()
            self.assertFalse(state['automatic_page'])
            self.assertEqual((state['page'], state['presented_page']), (2, 1))

    def test_wheel_command_checks_the_source_when_it_reaches_the_backend(self):
        from unittest.mock import patch

        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS / 'images/source_001')]))
        previous_input = session.input_revision
        session.handle(dict(action='open', paths=[str(ASSETS / 'images/source_002')]))
        self.assertNotEqual(session.input_revision, previous_input)
        command = dict(action='zoom-display', direction=1, settings={}, input_revision=previous_input)
        with patch.object(session, 'submit_refresh') as submit:
            self.assertIsNone(session.submit_refresh_command(command))
            submit.assert_not_called()
            command['input_revision'] = session.input_revision
            self.assertIs(session.submit_refresh_command(command), submit.return_value)
            submit.assert_called_once()

    def test_play_interval_tracks_supply_without_overwriting_manual_value(self):
        from unittest.mock import patch

        s = self.session
        s.handle(dict(action='open',paths=[str(ASSETS/'images')],settings=dict(choice_input_mode=1)))
        s.handle(dict(action='play',interval='0.001'))
        s.image_pipeline.supply_pacer.request('timed',[1],(1,1),0,1,10.)
        s.image_pipeline.supply_pacer.publish('timed',1,10.125)
        state,_ = s.snapshot()
        self.assertEqual((state['manual_interval'],state['interval'],state['interval_text']),('0.001',.125,'0.125'))
        # The scheduler learned 8 FPS while busy. Two seconds later the
        # rolling window also includes the idle second between completions.
        with patch('mulimgviewer.src.viewer_backend.perf_counter', return_value=12.125):
            s.image_pipeline.supply_pacer.request('timed',[2],(2,2),1,1,11.)
            s.image_pipeline.supply_pacer.publish('timed',2,11.125)
            self.assertIn('Supply: 0.50 FPS',s.resource_tip())
        self.assertIn('Requested: 1000.0 FPS',s.resource_tip())
        s.handle(dict(action='interval',interval='0.5'))
        self.assertEqual(s.play_interval(),.5)
        self.assertTrue(s.playing)
        self.assertEqual(len(s.resource_tip().splitlines()),4)

    def test_cache_edit_keeps_last_valid_value_without_applying_staged_sampling(self):
        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS / 'images/source_001')],
                            settings={'cache_frames': '3', 'cache_multiplier': '1'}))
        result = session.handle(dict(action='cache-settings', settings={
            'cache_frames': '0.5', 'cache_multiplier': '2', 'skip_frames': '7',
        }))
        self.assertEqual(result['values'], {'cache_frames': '3', 'cache_multiplier': '2'})
        self.assertEqual(result['invalid_fields'], ('cache_frames',))
        self.assertIn('current effective value: 3', result['errors']['cache_frames'])
        self.assertEqual(session.playback_controls().skip_frames, 0)
        self.assertFalse(session.waiting_for_page)

    def test_power_mode_change_does_not_leave_browser_waiting_for_an_unpublished_page(self):
        from time import monotonic

        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS / 'images/source_001')]))
        session.asynchronous = True
        before = session.revision
        session.handle(dict(action='power-mode', mode=4))
        deadline = monotonic() + 5
        while session.waiting_for_page and monotonic() < deadline:
            session.image_notice.wait(.05)
            session.collect_frame()
        self.assertFalse(session.waiting_for_page)
        self.assertGreater(session.revision, before)

    def test_unedited_refresh_interval_follows_a_new_recommendation(self):
        session = self.session
        session.set_input_video_mode(True)
        session.cfg.manual_interval = None
        session.cfg.interval = session.cfg.interval_recommend = 0.2
        job = session.begin_refresh_command({'action': 'refresh', 'settings': {}})
        session.cfg.interval = session.cfg.interval_recommend = 0.35
        result = session.finish_refresh_command(job, 'refresh')
        self.assertIsNone(session.cfg.manual_interval)
        self.assertEqual(result['values']['interval'], '0.35')

        result = session.handle({'action': 'refresh', 'settings': {'interval': '0.35'}, 'interval_edited': True})
        self.assertEqual(session.cfg.manual_interval, 0.35)
        self.assertEqual(result['values']['interval'], '0.35')

    def test_fractional_recommendation_does_not_become_the_manual_interval(self):
        session = self.session
        session.set_input_video_mode(True)
        session.cfg.manual_interval = .001
        period = 1001 / 30000
        session.cfg.interval = session.cfg.interval_recommend = period
        text = session.playback_controls().interval_text
        self.assertEqual(text, '0.034')
        for value in (text, str(period)):
            with self.subTest(value=value):
                settings = {'interval': value}
                captured = session.capture_input_settings(settings, 2, True, interval_edited=False)
                self.assertEqual(captured['interval'], '0.001')
                self.assertFalse(session.commit_interval(value, edited=False))
                self.assertEqual(session.cfg.manual_interval, .001)
                self.assertEqual(session.cfg.interval, period)

        captured = session.capture_input_settings({'interval': text}, 2, True, interval_edited=True)
        self.assertEqual(captured['interval'], text)
        session.commit_interval(text, edited=True)
        self.assertEqual(session.cfg.manual_interval, .034)

    def test_unedited_rounded_interval_follows_fractional_changes_during_refresh(self):
        session = self.session
        session.set_input_video_mode(True)
        session.cfg.manual_interval = None
        session.cfg.interval = session.cfg.interval_recommend = 1001 / 30000
        job = session.begin_refresh_command({'action': 'refresh', 'settings': {'interval': '0.034'}})
        session.cfg.interval = session.cfg.interval_recommend = .0401
        result = session.finish_refresh_command(job, 'refresh')
        self.assertIsNone(session.cfg.manual_interval)
        self.assertEqual(session.cfg.interval, .0401)
        self.assertEqual(result['interval_text'], '0.041')

    def test_invalid_interval_uses_the_same_fallback_when_editing_refreshing_and_playing(self):
        session = self.session
        session.load([str(ASSETS / 'images/source_001')], session.options)
        session.handle(dict(action='interval', interval='0.001'))
        result = session.handle(dict(action='play', interval='nan'))
        self.assertTrue(session.playing)
        self.assertEqual(result['manual_interval'], '1.0')
        session.handle(dict(action='pause'))
        result = session.handle(dict(action='interval', interval='bad'))
        self.assertEqual(result['manual_interval'], '1.0')
        result = session.handle(dict(action='refresh', settings={'interval': '-1'}))
        self.assertEqual(result['values']['interval'], '1.0')

    def test_snapshot_export_uses_clicked_encoding_and_rejects_stale_pick(self):
        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS/'images/source_001')],
                            settings=dict(save_format=0)))
        revision = session.revision
        destination = session.root/'export'
        session.handle(dict(action='save', directory=str(destination), output=0,
                            settings=dict(save_format=1, output_scale='1,1', png_compression=2)))
        session.save_future.result(timeout=30)
        self.assertFalse(session.saving)
        files = list(destination.rglob('*.png'))
        self.assertTrue(files, session.save_status)
        with Image.open(files[0]) as saved:
            self.assertEqual(saved.format,'PNG')
        self.assertEqual(session.options['save_format'],0)
        session.handle(dict(action='next'))
        with self.assertRaisesRegex(ValueError, 'selection changed'):
            session.handle(dict(action='save', directory=str(destination), output=1,
                                selection_only=True, selection=[revision,0]))

    def test_playback_save_preserves_the_clicked_frame_after_publication_advances(self):
        from unittest.mock import patch

        session = self.session
        source = ASSETS / 'images/source_001'
        session.load([str(source)], session.configure({'row_col': '1,1'}))
        revision = session.revision
        expected_files = list(session.manager.flist)
        self.assertGreater(session.manager.max_action_num, 1)
        session.seek(2)
        self.assertGreater(session.revision, revision)
        session.playing = True
        session.waiting_for_page = True

        output = session.root / 'saved'
        output.mkdir()
        jobs = []

        def save(job):
            jobs.append(job)
            return 'Save: success'

        with patch('mulimgviewer.src.export_controller.write_snapshot', side_effect=save):
            decision = session.press_export_button({}, str(output), 0, presented_revision=revision)
            self.assertEqual(decision['decision'], 'start')
            session.save_future.result(timeout=5)
        self.assertEqual(jobs[0].painted, 0)
        self.assertEqual(jobs[0].manager.action_count, 0)
        self.assertEqual(jobs[0].manager.flist, expected_files)
        self.assertEqual(session.presented_batch, 1)

    def test_save_button_freezes_page_and_settings_before_folder_selection(self):
        from unittest.mock import patch

        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS/'images/source_001')],
                            settings={'row_col': '1,1', 'save_format': 0}))
        settings = {'save_format': 1, 'output_scale': '1,1'}
        args = dict(action='export-button', directory='', output=0, settings=settings)
        discarded = session.handle(args)['ticket']
        session.handle(dict(action='cancel-export-directory', ticket=discarded))
        destination = session.root / 'export'
        destination.mkdir()
        self.assertEqual(session.handle(dict(action='export-directory', ticket=discarded,
                                             directory=str(destination))), {'started': False, 'retry': False})
        first = session.handle(args)
        self.assertEqual(first['decision'], 'choose-directory')
        removed_directory = destination / 'missing'
        removed_directory.mkdir()
        session.picker_locations.remember('output', removed_directory)
        removed_directory.rmdir()
        session.picker_locations.remember('export', removed_directory)
        missing = session.handle(dict(action='export-directory', ticket=first['ticket'],
                                      directory=str(removed_directory)))
        self.assertEqual(missing, {'started': False, 'retry': True, 'retry_directory': str(destination.resolve())})
        self.assertIn('Choose an output directory', session.export_state()['message'])
        displayed = session.revision
        session.handle(dict(action='next'))
        self.assertGreater(session.revision, displayed)
        self.assertFalse(session.waiting_for_page)
        for directory in ('', str(destination)):
            with self.subTest(directory=directory):
                stale = session.handle({**args, 'directory': directory, 'presented_revision': displayed})
                self.assertEqual(stale, {'decision': 'unavailable'})
                self.assertIn('Wait for the requested page', session.export_state()['message'])
        session.handle(dict(action='refresh', settings={'row_col': '1,2', 'save_format': 0}))
        with patch('mulimgviewer.src.export_controller.write_snapshot', return_value='Save: success') as write:
            self.assertTrue(session.handle(dict(action='export-directory', ticket=first['ticket'],
                                                directory=str(destination)))['started'])
            session.save_future.result(timeout=30)
            job = write.call_args.args[0]
        self.assertEqual((job.painted, job.manager.layout_params[0], job.manager.layout_params[35]), (0, [1, 1], 1))
        self.assertEqual(session.save_status, 'Save: success')
        self.assertFalse(session.handle(dict(action='export-directory', ticket=first['ticket'],
                                             directory=str(destination)))['started'])

    def test_algorithm_registry_changes_only_apply_algorithm_settings(self):
        from unittest.mock import patch

        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS/'images/source_001')],
                            settings={'row_col': '1,1', 'show_custom_func': True}))
        applied = session.options['gap']
        session.configuration({'action': 'draft', 'output': {'gap': '0,0,0,0,0,0,0,0,0,0'}})
        self.assertEqual(session.status_fields()[2][0], 'Settings changed; refresh to apply')
        revision = session.revision
        with patch('mulimgviewer.src.custom_func.main.install_algorithm', return_value='Gaussian Blur'):
            result = session.algorithms({'action': 'add', 'path': 'ignored'})
        self.assertEqual(result['names'][result['selection']], 'Gaussian Blur')
        self.assertGreater(session.revision, revision)
        self.assertEqual(session.options['gap'], applied)
        self.assertEqual(session._configuration_draft['gap'], '0,0,0,0,0,0,0,0,0,0')
        session.handle({'action': 'refresh', 'settings': {'gap': '0,0,0,0,0,0,0,0,0,0'}})
        self.assertNotEqual(session.status_fields()[2][0], 'Settings changed; refresh to apply')

    def test_only_unapplied_display_edits_prompt_for_refresh(self):
        session = self.session
        notice = 'Settings changed; refresh to apply'
        for field, changed in (('show_scale', '2,2'), ('title_show', False),
                               ('customfunc_choice', 1), ('foreground_slider', 128),
                               ('parallel_to_sequential', True), ('Magnifier_format', 2)):
            with self.subTest(field=field):
                original = session.options[field]
                session.configuration({'action': 'draft', 'output': {field: changed}})
                self.assertEqual(session.status_fields()[2][0], notice)
                session.configuration({'action': 'draft', 'output': {field: original, 'pdf_compression': 1}})
                self.assertNotEqual(session.status_fields()[2][0], notice)
        session.configuration({'action': 'draft', 'output': {'save_quality': 75}})
        self.assertEqual(session.status_fields()[2][0], notice)

    def test_scoped_index_search_can_cancel_without_closing_the_index(self):
        import json
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from time import monotonic, sleep
        from unittest.mock import patch
        from urllib.error import HTTPError
        from urllib.request import ProxyHandler, Request, build_opener
        from mulimgviewer.browser.app import start
        from mulimgviewer.src.index_model import IndexCatalog

        session = self.session
        session.load([str(ASSETS / 'images' / 'source_001')], session.options)
        with patch('webbrowser.open'):
            server = start(session)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = 'http://' + server.address
        headers = {'X-Viewer': '1', 'Origin': url, 'Content-Type': 'application/json'}

        def query(**data):
            request = Request(url + '/index', json.dumps(data).encode(), headers)
            with build_opener(ProxyHandler({})).open(request, timeout=6) as response:
                return json.load(response) if response.status != 204 else None

        scope = query(open_view=True)['scope']
        entered = Event()
        original = IndexCatalog.search

        def scan(model, text, view, stop, limit=10000):
            if text != 'slow':
                return original(model, text, view, stop, limit)
            entered.set()
            deadline = monotonic() + 4
            while not stop() and monotonic() < deadline:
                sleep(.01)
            self.assertTrue(stop(), 'The backend worker kept scanning after cancellation')
            return [], False

        with ThreadPoolExecutor(1) as worker, patch.object(IndexCatalog, 'search', scan):
            first = worker.submit(query, scope=scope, search='slow', search_revision=1)
            self.assertTrue(entered.wait(3))
            self.assertIsNone(query(scope=scope, cancel_search=True, search_revision=2))
            with self.assertRaises(HTTPError) as cancelled:
                first.result(timeout=5)
            self.assertEqual(cancelled.exception.code, 409)
            second = query(scope=scope, search='id:1', search_revision=3)
            self.assertEqual(second['matches'], [0])
            self.assertGreater(query(scope=scope, view=2)['total'], 0)

    def test_index_search_checks_context_again_after_work(self):
        from unittest.mock import patch
        from mulimgviewer.src.index_model import IndexCatalog

        session = self.session
        session.load([str(ASSETS / 'images')], {'choice_input_mode': 1, 'row_col': '1,2'})
        context = session.index_context()

        def search(*_args):
            session.handle({'action': 'refresh', 'settings': {'row_col': '1,1'}})
            return [0], False

        with patch.object(IndexCatalog, 'search', side_effect=search):
            with self.assertRaisesRegex(ValueError, 'Refresh the index'):
                session.search_index('id:1', 2, context)

    def test_index_probe_refreshes_cache_state_without_resetting_index_context(self):
        from unittest.mock import patch

        session = self.session
        session.load([str(ASSETS / 'images' / 'source_001')], session.options)
        catalog = session.index({'view': 2})
        with patch('mulimgviewer.src.viewer_session.index_cache_present', return_value=False):
            changed = session.index({'probe_rows': [0], 'context': catalog['context']})
        self.assertEqual(changed[0]['index'], 0)
        self.assertEqual(changed[0]['entry']['frame'], catalog['rows'][0]['frame'])
        self.assertNotEqual(changed[0]['entry']['cells'][-1], catalog['rows'][0]['cells'][-1])
        self.assertEqual(session.index_context(), catalog['context'])
        self.assertEqual(session.index({'probe_rows': [0], 'context': catalog['context'],
                                        'known_cache_status': {'0': catalog['rows'][0]['cells'][-1]}}), [])
        with self.assertRaisesRegex(ValueError, 'Invalid index rows'):
            session.index({'probe_rows': [0] * 81})

    def test_http_index_validates_context_without_fetching_rows(self):
        import json
        from unittest.mock import patch
        from urllib.error import HTTPError
        from urllib.request import Request, ProxyHandler, build_opener
        from mulimgviewer.browser.app import start

        self.session.load([str(ASSETS / 'images/source_001')], self.session.options)
        with patch('webbrowser.open'):
            server = start(self.session)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client = build_opener(ProxyHandler({}))
        origin = 'http://' + server.address

        def read(data):
            headers = {'X-Viewer': '1', 'Origin': origin, 'Content-Type': 'application/json'}
            with client.open(Request(origin + '/index', json.dumps(data).encode(), headers), timeout=5) as result:
                return json.load(result) if result.status == 200 else result.status

        scope = read({'open_view': True})['scope']
        catalog = read({'scope': scope, 'view': 2})
        self.assertEqual(len(catalog['column_widths']), len(catalog['columns']))
        validate = {'scope': scope, 'validate_context': True, 'context': catalog['context']}
        resolve = {'scope': scope, 'view': 2, 'context': catalog['context']}
        with patch.object(self.session, 'index_entry', side_effect=AssertionError('must not fetch rows')):
            self.assertEqual(read(validate), 204)
            for value, row in (
                (' 2 ', 1), ('9' * 18, catalog['total'] - 1), ('9' * 20, 0), ('-2', 0), ('x', 0),
            ):
                with self.subTest(value=value):
                    self.assertEqual(read({**resolve, 'row_identifier': value}), {'row': row})
            self.session.load([str(ASSETS / 'images/source_002')], self.session.options)
            for message in (validate, {**resolve, 'row_identifier': '2'}):
                with self.assertRaises(HTTPError) as stale:
                    read(message)
                self.assertEqual(stale.exception.code, 400)
                self.assertIn(b'Refresh the index', stale.exception.read())

    def test_index_queries_and_jumps_reject_rows_from_a_stale_layout(self):
        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS/'images')],
                            settings={'choice_input_mode': 1, 'row_col': '1,2'}))
        result = session.index({'view': 2})
        row = result['rows'][0]
        self.assertEqual(row['cells'][-1], 'Exists')
        self.assertIn(row['source'], row['details'])
        self.assertIn('Image / frame path', row['details'])
        session.handle(dict(action='refresh', settings={'row_col': '1,1'}))
        for request in ({'offset': 2}, {'search': 'id:2'}, {'export': True}):
            with self.assertRaisesRegex(ValueError, 'Refresh the index'):
                session.index({'view': 2, 'context': result['context'], **request})
        with self.assertRaisesRegex(ValueError, 'Refresh the index'):
            session.handle(dict(action='index-jump', view=2, index=999999, context=result['context']))
        self.assertNotEqual(session.index({'view': 2})['context'], result['context'])

    def test_search_jump_and_locate_same_custom_algorithm_cell(self):
        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS/'images')], settings=dict(
            choice_input_mode=1,row_col='1,2',show_custom_func=True,show_original_panel=True,
            show_all_func_layout='2,1')))
        index = session.index(dict(view=2))
        rank = next(i for i,row in enumerate(index['rows']) if row['algorithm_path'])
        self.assertTrue(Path(index['rows'][rank]['frame']).is_file())
        self.assertEqual(session.index(dict(view=2,search=f'id:{rank+1}'))['matches'],[rank])
        session.handle(dict(action='index-jump',view=2,index=rank))
        self.assertEqual(session.index(dict(view=2,locate=True))['offset'],rank)

    def test_cancelled_source_and_refresh_keep_the_current_page_and_release_the_session(self):
        from concurrent.futures import CancelledError
        from unittest.mock import patch

        session = self.session
        folder = str(ASSETS / 'images/source_001')
        options = {'choice_input_mode': 0, 'row_col': '1,1'}
        session.handle(dict(action='open', paths=[folder], settings=options))
        before, frame = session.snapshot()
        for method, submit, message in (
            ('_prepare_input', lambda: session.submit_load([folder], options), 'Source selection is no longer active'),
            ('_prepare_image_refresh', lambda: session.submit_refresh(options), 'Refresh is no longer active'),
        ):
            with self.subTest(method=method):
                with patch.object(session, method, side_effect=CancelledError()):
                    with self.assertRaisesRegex(RuntimeError, message):
                        submit().result(timeout=10)
                self.assertFalse(session.replacing_input)
                self.assertTrue(session.has_status_error(message))
                state, image = session.snapshot()
                self.assertEqual((state['revision'], state['page'], image),
                                 (before['revision'], before['page'], frame))
        session.submit_refresh(options).result(timeout=10)
        self.assertFalse(session.has_status_error('Refresh is no longer active'))

    def test_double_click_clears_only_the_canvas_the_browser_clicked(self):
        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS / 'images/source_001')],
                            settings={'choice_input_mode': 0, 'row_col': '1,1'}))
        previous = session.revision
        session.handle({'action': 'next'})
        self.assertGreater(session.revision, previous)
        session.boxes.append([3, 4, 18, 20])
        clear = dict(action='clear', gesture='double-click', select_box=False)
        session.handle(dict(clear, revision=previous))
        self.assertEqual(len(session.boxes), 1)
        session.handle(dict(clear, revision=session.revision))
        self.assertFalse(session.boxes)

    def test_canvas_use_during_presentation_reports_retry_without_editing(self):
        session = self.session
        session.load([str(ASSETS / 'images/source_001')], session.configure({'row_col': '1,1'}))
        revision = session.revision
        args = dict(action='canvas-press', points=[2, 2], revision=revision, tool='rotate')
        with self.assertRaisesRegex(ValueError, 'Wait for the requested page'):
            session.handle({**args, 'presentation_pending': True})
        self.assertEqual(session.revision, revision)
        with self.assertRaisesRegex(ValueError, 'The page changed'):
            session.handle({**args, 'revision': revision - 1})
        context = session.handle({**args, 'tool': 'magnifier', 'context': True, 'revision': revision - 1})
        self.assertIsNone(context['slot'])
        self.assertFalse(context['can_create_box'])
        self.assertEqual(context['boxes'], 0)

    def test_live_playback_settings_and_index_wait_for_input_replacement(self):
        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS / 'images/source_001')],
                            settings={'choice_input_mode': 0, 'row_col': '1,1'}))
        mode = session.options['power_mode']
        interval = session.playback_controls().manual_interval
        session._input_replacing.set()
        try:
            for operation in (
                lambda: session.change_power_mode(1 if mode != 1 else 2),
                lambda: session.set_playback_interval('0.123', edited=True),
                session.can_open_index,
                lambda: session.handle({'action': 'power-mode', 'mode': 2}),
                lambda: session.handle({'action': 'interval', 'interval': '0.123'}),
                lambda: session.handle({'action': 'index-available'}),
            ):
                with self.assertRaisesRegex(ValueError, 'A source selection is already loading'):
                    operation()
            self.assertEqual(session.options['power_mode'], mode)
            self.assertEqual(session.playback_controls().manual_interval, interval)
        finally:
            session._input_replacing.clear()
        self.assertTrue(session.handle({'action': 'index-available'})['available'])
        self.assertEqual(session.handle({'action': 'interval', 'interval': '0.123'})['manual_interval'], '0.123')

    def test_context_menu_is_unavailable_only_during_input_replacement(self):
        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS / 'images/source_001')],
                            settings={'choice_input_mode': 0, 'row_col': '1,1'}))
        revision = session.revision
        args = dict(action='canvas-press', points=[0, 0], context=True, revision=revision)
        session._input_replacing.set()
        try:
            self.assertIsNone(session.press_canvas(0, 0, context=True))
            self.assertIsNone(session.handle(args))
            self.assertEqual(session.handle({'action': 'canvas-menu-available'}), {'available': False})
        finally:
            session._input_replacing.clear()
        self.assertEqual(session.handle({'action': 'canvas-menu-available'}), {'available': True})
        self.assertEqual(session.handle(args)['revision'], revision)

    def test_box_commands_ignore_an_empty_canvas(self):
        session = self.session
        self.assertFalse(session.has_source)
        previous_status = session.status_fields()
        self.assertEqual(session.handle({'action': 'delete-box', 'select_box': True}), {})
        self.assertEqual(session.handle({'action': 'clear', 'gesture': 'double-click', 'revision': 0}), {})
        self.assertIsNone(session.handle({'action': 'nudge-box', 'dx': 1, 'dy': 0}))
        self.assertEqual(session.status_fields(), previous_status)
        self.assertEqual(session.boxes, [])
        self.assertIsNone(session.frame)

    def test_context_menu_can_open_without_a_source(self):
        session = self.session
        self.assertFalse(session.has_source)
        menu = session.handle(dict(action='canvas-press', points=[-1, -1], context=True,
                                   revision=session.revision, tool='magnifier'))
        self.assertIsNone(menu['slot'])
        self.assertFalse(menu['can_create_box'])
        self.assertFalse(menu['can_edit_box'])
        self.assertFalse(session.has_source)

    def test_index_locate_respects_the_canvas_revision_supplied_by_the_browser(self):
        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS / 'images/source_001')],
                            settings={'choice_input_mode': 0, 'row_col': '1,2'}))
        session.jump_to_index_item(0, 1)
        previous = session.revision
        expected = session.index_location()
        self.assertEqual(expected['rank'], 1)
        session.handle({'action': 'next'})
        self.assertGreater(session.revision, previous)
        current = session.index(dict(view=2, locate=True))
        self.assertGreater(current['offset'], 0)
        previous_page = session.index(dict(view=2, locate=True, presented_revision=previous))
        self.assertTrue(previous_page['located'])
        self.assertEqual(previous_page['offset'], expected['row'])
        self.assertLess(previous_page['offset'], current['offset'])
        self.assertEqual(previous_page['context'], current['context'])
        presented = session.index(dict(view=2, locate=True, presented_revision=session.revision))
        self.assertTrue(presented['located'])
        self.assertEqual(presented['offset'], current['offset'])
        unknown = session.index(dict(view=2, locate=True, presented_revision=0))
        self.assertFalse(unknown['located'])
        session.handle(dict(action='open', paths=[str(ASSETS / 'images/source_001')],
                            settings={'choice_input_mode': 0, 'row_col': '1,2'}))
        replaced = session.index(dict(view=2, locate=True, presented_revision=previous))
        self.assertFalse(replaced['located'])

    def test_source_index_jump_selects_the_matching_parallel_source(self):
        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS/'videos')], settings=dict(
            choice_input_mode=1, video_mode=True, row_col='1,2')))
        session.handle(dict(action='index-jump', view=0, index=1))
        row = session.index(dict(view=2, locate=True))['rows'][0]
        self.assertEqual(Path(row['source']).name, 'source_002.mp4')

    def test_legacy_browser_font_restores_the_same_file_after_catalog_change(self):
        from mulimgviewer.src.config_values import write_config
        from mulimgviewer.src.render_layout import legacy_browser_title_fonts

        session = self.session
        legacy = legacy_browser_title_fonts()
        old_index = len(legacy) - 1
        path = session.root / 'legacy.json'
        write_config(path, {'output': {'title_font': old_index}})
        restored = session._configuration_store().read(path, legacy_fonts=legacy)['output']
        self.assertEqual(Path(session.fonts[restored['title_font']]), legacy[old_index])
        session.configuration(dict(action='save', output=restored, settings_sections=session.sections))
        self.assertEqual(session.configuration(dict(action='load'))['output']['title_font'], restored['title_font'])

    def test_sidebar_width_uses_the_shared_configuration_and_resets(self):
        root = self.session.root / 'sidebar-config'
        root.mkdir()
        path = root / 'browser.json'
        session = BrowserSession(path)
        self.addCleanup(session.close)
        sections = session.preferences({})['settings_sections']
        session.configuration({'action': 'sidebar-width', 'width': 425})
        session.configuration({'action': 'save', 'output': {}, 'settings_sections': sections})
        self.assertEqual(session.preferences({})['sidebar_width'], 425)
        with self.assertRaises(ValueError):
            session.configuration({'action': 'sidebar-width', 'width': True})
        resumed = BrowserSession(path)
        self.addCleanup(resumed.close)
        self.assertEqual(resumed.preferences({})['sidebar_width'], 425)
        resumed.configuration({'action': 'reset'})
        self.assertIsNone(resumed.preferences({})['sidebar_width'])
        self.assertEqual(resumed.configuration({'action': 'load'})['window_state']['sidebar_width_dip'], 425)
        resumed.configuration({'action': 'sidebar-width', 'width': None})
        self.assertIsNone(resumed.preferences({})['sidebar_width'])

    def test_manual_configuration_remains_separate_from_factory_and_session(self):
        session = self.session
        sections = {**session.sections,'input_settings_pane': True}
        session.configuration(dict(action='save',output=dict(interval='0.43'),settings_sections=sections))
        session.handle(dict(action='power-mode',mode=4))
        self.assertEqual(session.budget_key,(4,False))
        self.assertEqual(session.configuration(dict(action='load'))['output']['interval'],'0.43')
        self.assertTrue(session.configuration(dict(action='load'))['settings_sections']['input_settings_pane'])
        self.assertEqual(session.configuration(dict(action='reset'))['output'],session.defaults)

    def test_live_settings_preserve_other_draft_values_and_rebudget_empty_session(self):
        session = self.session
        session.configuration(dict(action='draft', output={'interval': '.43', 'video_mode': True}))
        session.handle(dict(action='power-mode', mode=4))
        fields = {field['name']: field['value'] for field in session.fields()}
        self.assertEqual((fields['interval'], fields['video_mode'], fields['power_mode']), ('0.43', True, 4))
        self.assertEqual(session.budget_key, (4, False))

        session.handle(dict(action='video-mode', enabled=True))
        fields = {field['name']: field['value'] for field in session.fields()}
        self.assertEqual(fields['interval'], '0.43')
        self.assertEqual(session.budget_key, (4, True))

    def test_failed_video_open_preserves_source_page_and_live_pipeline(self):
        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS / 'videos')], settings={
            'video_mode': True, 'choice_input_mode': 1, 'row_col': '1,2',
        }))
        session.handle(dict(action='seek', page=2))
        previous_frame = session.frame
        previous_pipeline = session.video_pipeline
        corrupt = session.root / 'corrupt.mp4'
        corrupt.write_bytes(b'invalid video')
        with self.assertRaises(ValueError):
            session.handle(dict(action='open', paths=[str(corrupt)], settings={'choice_input_mode': 0}))
        self.assertIs(session.video_pipeline, previous_pipeline)
        state, path = session.snapshot()
        self.assertEqual(state['page'], 2)
        self.assertEqual(path, previous_frame)
        self.assertEqual(state['status_fields'][0][0], 'Video | Input error')
        self.assertIn('corrupt.mp4', state['status_fields'][2][0])
        session.handle(dict(action='next'))
        self.assertEqual(session.snapshot()[0]['page'], 3)
        self.assertTrue(session.frame.is_file())

    def test_parallel_path_list_opens_relative_entries_and_exports_loaded_order(self):
        session = self.session
        with tempfile.TemporaryDirectory(dir=session.root) as workspace:
            root = Path(workspace)
            shutil.copytree(ASSETS / 'images', root / 'images')
            listing = root / 'comparison.txt'
            listing.write_text('"images/source_002"\nimages/source_001\nimages/source_002\n', encoding='utf-8-sig')
            session.handle(dict(action='open-parallel-list', path=str(listing)))
            result = session.handle(dict(action='save-parallel-list', directory=str(root)))
            self.assertEqual(session.status_fields()[2][0], f"Exported: {result['path']}")
            self.assertEqual(Path(result['path']).read_text(encoding='utf-8').splitlines(),
                             [str(root / 'images' / name) for name in ('source_002', 'source_001', 'source_002')])

    def test_manual_source_history_follows_active_media_and_ignores_failed_load(self):
        session = self.session
        sources = [str(ASSETS / 'images' / name) for name in ('source_002', 'source_001')]
        session.handle(dict(action='open', paths=sources, settings={'choice_input_mode': 2}))
        self.assertEqual(list(session.handle(dict(action='manual-sources'))['paths']), sources)
        with self.assertRaises(OSError):
            session.handle(dict(action='open', paths=[str(session.root / 'missing')]))
        self.assertEqual(list(session.handle(dict(action='manual-sources'))['paths']), sources)
        session.handle(dict(action='video-mode', enabled=True))
        self.assertEqual(list(session.handle(dict(action='manual-sources'))['paths']), [])
        session.handle(dict(action='video-mode', enabled=False))
        self.assertEqual(list(session.handle(dict(action='manual-sources'))['paths']), sources)

    def test_cancel_input_reports_status_and_keeps_existing_page(self):
        session = self.session
        session.load([str(ASSETS / 'images/source_001')], session.options)
        frame = session.frame
        session.handle(dict(action='cancel-input', mode=3, video=True))
        self.assertEqual(session.frame, frame)
        status = session.status_fields()
        self.assertEqual(status[0][0], 'Video | Cancelled')
        self.assertIn('Input selection cancelled', status[2][0])

    def test_stale_manual_source_cancel_preserves_a_newer_input(self):
        session = self.session
        first = ASSETS / 'images/source_001'
        second = ASSETS / 'images/source_002'
        session.handle({'action': 'open', 'paths': [str(first)]})
        editor = session.handle({'action': 'manual-sources', 'video': False})
        session.handle({'action': 'open', 'paths': [str(second)]})
        status = session.status_fields()
        session.handle({'action': 'cancel-input', 'mode': 2, 'video': False,
                        'input_revision': editor['input_revision']})
        self.assertEqual(session.sources, [str(second)])
        self.assertEqual(session.status_fields(), status)

    def test_pause_and_save_controls_are_safe_before_a_source_is_opened(self):
        for action in ('pause', 'cancel-save', 'resume-save'):
            self.assertIsNone(self.session.handle(dict(action=action)))
        self.assertFalse(self.session.playing)


    def test_refresh_discovers_new_images_without_reopening_unchanged_folders(self):
        from threading import Event, current_thread
        from unittest.mock import patch
        from mulimgviewer.src.data import ImgData

        session = self.session
        folder = session.root / 'photos'
        folder.mkdir()
        Image.new('RGB', (32, 32)).save(folder / '01.png')
        session.handle(dict(action='open', paths=[str(folder)], settings={'row_col': '1,1'}))
        init = ImgData.init
        entered, release = Event(), Event()
        caller = current_thread()

        def delayed_scan(candidate, *args, **kwargs):
            self.assertIsNot(current_thread(), caller)
            entered.set()
            self.assertTrue(release.wait(5))
            return init(candidate, *args, **kwargs)

        with patch.object(ImgData, 'init', autospec=True, side_effect=delayed_scan) as scan:
            session.handle(dict(action='refresh', settings={'show_scale': '0.5,0.5'}))
            scan.assert_not_called()
            old_frame = session.frame
            Image.new('RGB', (32, 32)).save(folder / '02.png')
            job = session.begin_refresh(session.options, page=2)
            try:
                self.assertTrue(entered.wait(2))
                with session.lock:
                    self.assertIs(session.frame, old_frame)
                    self.assertIn('Loading images', session.status_fields()[2][0])
            finally:
                release.set()
            job.future.result(timeout=5)
            session.finish_refresh(job)
            scan.assert_called_once()
            self.assertEqual(session.manager.max_action_num, 2)
            self.assertEqual(Path(session.manager.flist[0]).name, '02.png')

    def test_refresh_without_a_source_reports_the_current_mode_prompt(self):
        session = self.session
        for video, name in ((False, 'image'), (True, 'video')):
            with self.subTest(video=video):
                session.cancel_source_selection(0, video)
                outcome = session.submit_refresh({'video_mode': video}).result(timeout=2)
                self.assertIsNone(outcome.result.page)
                fields = session.status_fields()
                self.assertEqual(fields[0][0], f'{name.title()} | Ready')
                self.assertIn(f'please select an {name} input' if not video else 'please select a video input',
                              fields[2][0])

    def test_pending_refresh_preserves_the_latest_manual_navigation(self):
        from threading import Event
        from unittest.mock import patch

        session = self.session
        session.load([str(ASSETS / 'images' / 'source_001')], {'row_col': '1,1'})
        for method in ('seek', 'advance'):
            with self.subTest(method=method):
                session.seek(1)
                started, release = Event(), Event()
                prepare = session._prepare_image_refresh

                def delayed(*args):
                    started.set()
                    if not release.wait(5):
                        raise TimeoutError('Test did not release refresh')
                    return prepare(*args)

                with patch.object(session, '_prepare_image_refresh', side_effect=delayed):
                    pending = session.submit_refresh({}, page=1)
                    try:
                        self.assertTrue(started.wait(2))
                        session.call(lambda: session.seek(2) if method == 'seek' else session.advance(1))
                    finally:
                        release.set()
                    self.assertEqual(pending.result(timeout=5).result.page, 1)
                    self.assertEqual(session.requested_page(), 1)

    def test_input_mode_and_open_validation_use_the_shared_status(self):
        session = self.session
        session.handle({'action': 'input-mode', 'mode': 2})
        self.assertIn('Parallel manual', session.status_fields()[2][0])
        with self.assertRaisesRegex(ValueError, 'Invalid setting: row_col'):
            session.submit_load([], {'choice_input_mode': 2, 'row_col': False})
        fields = session.status_fields()
        self.assertIn('Input error', fields[0][0])
        self.assertIn('Invalid setting: row_col', fields[2][0])

    def test_invalid_refresh_preserves_page_and_config(self):
        s = self.session
        s.load([str(ASSETS/'images/source_001')], s.options)
        s.handle(dict(action='next'))
        before, image = s.snapshot()
        with self.assertRaises(ValueError) as invalid:
            s.handle(dict(action='refresh',settings=dict(row_col='bad')))
        self.assertEqual(s.status_fields()[2][0], str(invalid.exception))
        state, current = s.snapshot()
        self.assertEqual((state['page'],current),(before['page'],image))
        self.assertTrue(current.is_file())
        s.handle(dict(action='previous'))
        s.handle(dict(action='play'))
        s.tick()
        self.assertEqual(s.snapshot()[0]['page'],1)

    def test_large_dataset_writes_the_sources_index_into_the_output_folder(self):
        from mulimgviewer.src.index_model import export_filename

        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS / 'images')], settings={
            'choice_input_mode': 1, 'row_col': '1,2',
        }))
        output = session.root / 'test-output'
        output.mkdir()
        session.set_export_directory(output)
        session.manager.dataset_mode = False
        data = session.index({'view': 2})
        self.assertFalse(data['automatic_export'])
        self.assertIsNone(session.export_dataset_index(data['context']))
        session.manager.dataset_mode = True
        self.assertTrue(session.index({'view': 2})['automatic_export'])
        path = session.export_dataset_index(data['context'])
        self.assertEqual(path, output / export_filename(0, False))
        self.assertTrue(path.read_bytes().startswith(b'PK'))

    def test_queued_refresh_is_cancelled_when_session_closes(self):
        from queue import Queue
        from unittest.mock import patch

        session = BrowserSession(asynchronous=True)
        queued = Queue()

        try:
            session.load([str(ASSETS / 'images')], {'choice_input_mode': 1})
            old_scale = session.options['show_scale']
            with patch.object(session, '_dispatch', side_effect=lambda callback: queued.put(callback)):
                result = session.submit_refresh({'show_scale': '0.37,0.37'}, page=1)
                commit = queued.get(timeout=10)
                self.assertFalse(result.done())
                self.assertEqual(session.options['show_scale'], old_scale)
        finally:
            session.close()
        self.assertTrue(result.cancelled())
        commit()
        self.assertEqual(session.options['show_scale'], old_scale)
        self.assertFalse(session.root.exists())

    def test_queued_source_completion_handles_cancelled_waiters_and_closed_sessions(self):
        from queue import Queue
        from unittest.mock import patch

        for close in (False, True):
            with self.subTest(close=close):
                session = BrowserSession(asynchronous=True)
                queued = Queue()

                def dispatch(callback, *args):
                    queued.put((callback, args))

                try:
                    with patch.object(session, '_dispatch', side_effect=dispatch):
                        result = session.submit_load([str(ASSETS / 'images')], {'choice_input_mode': 1})
                        callback, args = queued.get(timeout=10)
                        self.assertFalse(result.done())
                        self.assertEqual(session.input_revision, 0)
                    if not close:
                        self.assertTrue(result.cancel())
                        callback(*args)
                        self.assertEqual(session.input_revision, 1)
                finally:
                    session.close()
                self.assertTrue(result.cancelled())
                if close:
                    callback(*args)
                    self.assertEqual(session.input_revision, 0)
                self.assertFalse(session.root.exists())

    def test_closing_browser_session_while_initial_input_is_pending(self):
        from threading import Event, Thread
        from unittest.mock import patch
        from mulimgviewer.browser.app import start

        session = BrowserSession()
        release, finished = Event(), Event()

        def open_slow_folder(*args, **kwargs):
            release.wait(5)
            raise ValueError('Source interrupted')

        with patch('webbrowser.open'), patch.object(session, '_prepare_input', open_slow_folder):
            server = start(session, input_path='sample')

        def close_session():
            session.close()
            finished.set()

        try:
            Thread(target=close_session, daemon=True).start()
            self.assertTrue(session.closed.wait(3))
            release.set()
            self.assertTrue(finished.wait(3), 'Closing the session blocked on its input callback')
            self.assertFalse(session.root.exists())
        finally:
            release.set()
            server.shutdown()
            server.server_close()

    def test_closing_index_cancels_manual_and_automatic_workbooks(self):
        import json
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from unittest.mock import patch
        from urllib.error import HTTPError
        from urllib.request import Request, ProxyHandler, build_opener
        from mulimgviewer.browser.app import start
        from mulimgviewer.src import viewer_session
        from mulimgviewer.src.index_model import export_filename

        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS / 'images')], settings={
            'choice_input_mode': 1, 'row_col': '1,2',
        }))
        output = session.root / 'test-output'
        output.mkdir()
        session.set_export_directory(output)
        session.manager.dataset_mode = True
        existing = output / export_filename(0, False)
        existing.write_bytes(b'existing file')
        with patch('webbrowser.open'):
            server = start(session)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        origin = 'http://' + server.address
        headers = {'Origin': origin, 'X-Viewer': '1', 'Content-Type': 'application/json'}

        def request(data):
            client = build_opener(ProxyHandler({}))
            with client.open(Request(origin + '/index', json.dumps(data).encode(), headers), timeout=5) as reply:
                return reply.read()

        write = viewer_session.write_index_xlsx
        for action in ('export', 'automatic_export', 'save_workbook'):
            with self.subTest(action=action):
                scope = json.loads(request({'open_view': True}))['scope']
                entered, release = Event(), Event()

                def write_when_ready(path, model, view, cancelled, **options):
                    entered.set()
                    self.assertTrue(release.wait(4))
                    self.assertTrue(cancelled())
                    return write(path, model, view, cancelled, **options)

                with patch.object(viewer_session, 'write_index_xlsx', write_when_ready), ThreadPoolExecutor(1) as pool:
                    data = {action: True, 'scope': scope}
                    if action == 'save_workbook':
                        data.update(directory=str(output), name=existing.name, view=0, overwrite=True)
                    exporting = pool.submit(request, data)
                    try:
                        self.assertTrue(entered.wait(3))
                        request({'close_view': True, 'scope': scope})
                    finally:
                        release.set()
                    with self.assertRaises(HTTPError) as failure:
                        exporting.result(timeout=4)
                    self.assertEqual(failure.exception.code, 409)
                with self.assertRaises(HTTPError) as closed:
                    request({'scope': scope, 'view': 2})
                self.assertEqual(closed.exception.code, 409)
                self.assertEqual(existing.read_bytes(), b'existing file')

    def test_index_search_and_export_leave_browser_playback_session_available(self):
        import json
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from unittest.mock import patch
        from urllib.request import Request, ProxyHandler, build_opener
        from mulimgviewer.browser.app import start
        from mulimgviewer.src import viewer_session

        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS / 'images')], settings={
            'choice_input_mode': 1, 'row_col': '1,2',
        }))
        with patch('webbrowser.open'):
            server = start(session)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        origin = 'http://' + server.address
        headers = {'Origin': origin, 'X-Viewer': '1', 'Content-Type': 'application/json'}

        def read(endpoint, data=None):
            body = json.dumps(data).encode() if data is not None else None
            request = Request(origin + endpoint, body, headers)
            with build_opener(ProxyHandler({})).open(request, timeout=4) as response:
                return response.read(), response.headers

        for name, method, data in (
            ('search', viewer_session.IndexCatalog, {'view': 0, 'search': 'ID:2'}),
            ('write_index_xlsx', viewer_session, {'view': 2, 'export': True}),
        ):
            with self.subTest(operation=name):
                entered, release = Event(), Event()
                original = getattr(method, name)

                def hold(*args, **kwargs):
                    entered.set()
                    if not release.wait(8):
                        raise TimeoutError('Index did not resume')
                    return original(*args, **kwargs)

                with patch.object(method, name, hold), ThreadPoolExecutor(1) as workers:
                    pending = workers.submit(read, '/index', data)
                    try:
                        self.assertTrue(entered.wait(4))
                        snapshot = json.loads(read('/state')[0])
                        self.assertGreater(snapshot['total'], 1)
                        read('/command', {'action': 'next'})
                        self.assertEqual(json.loads(read('/state')[0])['page'], snapshot['page'] + 1)
                    finally:
                        release.set()
                    body, response_headers = pending.result(timeout=4)
                if name == 'search':
                    self.assertEqual(json.loads(body), {'view': 2, 'matches': [1], 'limited': False})
                else:
                    self.assertTrue(body.startswith(b'PK'))
                    self.assertIn('.xlsx', response_headers['Content-Disposition'])

    def test_index_workbook_can_use_a_local_filename_and_requires_overwrite_confirmation(self):
        import json
        from unittest.mock import patch
        from urllib.request import Request, build_opener, ProxyHandler
        from urllib.error import HTTPError
        from zipfile import is_zipfile
        from mulimgviewer.browser.app import start

        with patch('webbrowser.open'):
            server = start(self.session)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        client = build_opener(ProxyHandler({}))
        origin = 'http://' + server.address
        headers = {'Origin': origin, 'X-Viewer': '1', 'Content-Type': 'application/json'}

        def post(path, data):
            with client.open(Request(origin + path, json.dumps(data).encode(), headers), timeout=5) as response:
                return json.loads(response.read() or 'null')

        post('/command', {'action': 'open', 'paths': [str(ASSETS / 'images/source_001')]})
        scope = post('/index', {'open_view': True})['scope']
        table = post('/index', {'scope': scope, 'view': 1})
        self.assertTrue(table['export_name'].endswith('.xlsx'))
        target = self.session.root / 'review.xlsx'
        request = {'scope': scope, 'context': table['context'], 'view': 1,
                   'save_workbook': True, 'directory': str(target.parent), 'name': target.name}

        target.write_bytes(b'keep')
        preview = {**request, 'save_workbook': False, 'preview_workbook': True}
        self.assertEqual(post('/index', preview), {'path': str(target), 'exists': True})
        self.assertEqual(post('/index', request), {'path': str(target), 'exists': True})
        self.assertEqual(target.read_bytes(), b'keep')
        self.assertEqual(post('/index', {**request, 'overwrite': True}), {'path': str(target), 'exists': False})
        self.assertTrue(is_zipfile(target))
        new_target = target.with_name('new-review.xlsx')
        self.assertFalse(post('/index', {**request, 'name': new_target.name})['exists'])
        self.assertTrue(is_zipfile(new_target))
        with self.assertRaises(HTTPError) as invalid:
            post('/index', {**request, 'name': 'invalid.txt'})
        self.assertEqual(invalid.exception.code, 400)

    def test_http_performance_tooltip_waits_for_shared_updates(self):
        from concurrent.futures import ThreadPoolExecutor
        from threading import Event
        from unittest.mock import patch
        from urllib.request import ProxyHandler, Request, build_opener
        import json
        from mulimgviewer.browser.app import start

        session = self.session
        session.resource_monitor.close()
        session.resource_monitor.thread.join(timeout=3)
        self.assertFalse(session.resource_monitor.thread.is_alive())
        with patch('webbrowser.open'):
            server = start(session)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        url = 'http://' + server.address + '/power-tooltip'
        urlopen = build_opener(ProxyHandler({})).open
        headers = {'X-Viewer': '1'}

        def update_since(sequence):
            request = Request(url, headers={**headers, 'X-Performance-After': str(sequence)})
            with urlopen(request, timeout=3) as response:
                return json.load(response)

        waiting = Event()
        wait_for_update = session.wait_for_performance_update

        def checked_wait(sequence, *, timeout):
            waiting.set()
            return wait_for_update(sequence, timeout=timeout)

        initial = update_since(-1)
        with urlopen(Request(url, headers=headers), timeout=3) as response:
            self.assertEqual(response.read().decode(), initial['text'])
        with ThreadPoolExecutor(max_workers=1) as worker, \
                patch.object(session, 'wait_for_performance_update', side_effect=checked_wait):
            with session.lock:
                update = worker.submit(update_since, initial['sequence'])
                self.assertTrue(waiting.wait(2))
                self.assertFalse(update.done())
                session.change_power_mode(4 if session.options['power_mode'] != 4 else 1)
                changed = update.result(timeout=3)
            self.assertGreater(changed['sequence'], initial['sequence'])
            self.assertEqual(changed['text'], session.resource_tip())
            waiting.clear()
            update = worker.submit(update_since, changed['sequence'])
            self.assertTrue(waiting.wait(2))
            session.resource_monitor.notify()
            self.assertGreater(update.result(timeout=3)['sequence'], changed['sequence'])

    def test_http_accepts_large_manual_source_lists(self):
        import json
        from concurrent.futures import Future
        from unittest.mock import patch
        from urllib.error import HTTPError
        from urllib.request import ProxyHandler, Request, build_opener
        from mulimgviewer.browser.app import start

        session = self.session
        with patch('webbrowser.open'):
            server = start(session)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        origin = 'http://' + server.address
        headers = {'Origin': origin, 'X-Viewer': '1', 'Content-Type': 'application/json'}
        urlopen = build_opener(ProxyHandler({})).open
        paths = [f'C:/media/source_{i:04d}/' + 'example_' * 10 + '.mp4' for i in range(700)]
        payload = json.dumps({'action': 'open', 'manual_text': '\n'.join(paths)}).encode()
        self.assertGreater(len(payload), 64 * 1024)
        loaded = Future()
        loaded.set_result(None)
        with patch.object(session, 'submit_load', return_value=loaded) as submit:
            with urlopen(Request(origin + '/command', payload, headers), timeout=5) as response:
                self.assertEqual(response.status, 204)
            received = submit.call_args.kwargs['manual_text']
            self.assertEqual(session.parse_parallel_paths(received), paths)
            oversized_draft = json.dumps({'action': 'draft', 'value': 'x' * 65536}).encode()
            with self.assertRaises(HTTPError) as rejected:
                urlopen(Request(origin + '/configuration', oversized_draft, headers), timeout=5)
            self.assertEqual(rejected.exception.code, 413)

    def test_http_streams_source_text_larger_than_the_command_limit(self):
        import json
        from concurrent.futures import Future
        from unittest.mock import patch
        from urllib.request import ProxyHandler, Request, build_opener
        from mulimgviewer.browser.app import start

        with patch('webbrowser.open'):
            server = start(self.session)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        origin = 'http://' + server.address
        headers = {'Origin': origin, 'X-Viewer': '1', 'Content-Type': 'text/plain; charset=utf-8'}
        metadata = json.dumps({'settings': {'choice_input_mode': 2}, 'input_feedback': True})
        text = ('C:/media/' + '\u56fe' * 110 + '\r\n') * 26000
        payload = (metadata + '\n' + text).encode()
        self.assertGreater(len(payload), 8 * 1024 * 1024)
        complete = Future()
        complete.set_result({'video_mode': False})
        urlopen = build_opener(ProxyHandler({})).open
        with patch.object(self.session, 'submit_load', return_value=complete) as submit:
            with urlopen(Request(origin + '/open-sources', payload, headers), timeout=12) as response:
                self.assertEqual(json.load(response), {'video_mode': False})
            self.assertEqual(submit.call_args.kwargs['manual_text'], text)
            self.assertTrue(submit.call_args.kwargs['include_playback'])

    def test_standalone_window_uses_profile_geometry_without_overwriting_desktop(self):
        import json
        from unittest.mock import Mock, patch
        from mulimgviewer.src.config_values import SessionProfile
        from mulimgviewer.browser.app import start

        profile = SessionProfile(self.session.root / 'window.json')
        profile.update_window_state({'x': 20, 'y': 25, 'w': 800, 'h': 600})
        session = BrowserSession(session_profile=profile)
        self.addCleanup(session.close)
        bounds = {'x': -500, 'y': 45, 'w': 1050, 'h': 680}
        session.configuration({'action': 'browser-window', 'revision': 3, 'bounds': bounds})
        session.configuration({'action': 'browser-window', 'revision': 2, 'bounds': {**bounds, 'w': 300}})
        self.assertEqual(profile.read()['window_state']['w'], 800)
        self.assertEqual(session.browser_window_state(), (bounds, False))
        session.configuration({'action': 'browser-window', 'revision': 4, 'bounds': None, 'maximized': True})
        session.configuration({'action': 'browser-window', 'revision': 3, 'bounds': bounds})
        self.assertEqual(session.browser_window_state(), (bounds, True))
        process = Mock()
        process.poll.return_value = 0
        with patch('mulimgviewer.browser.app._standalone_browser', return_value='chromium'), \
                patch('mulimgviewer.browser.app.subprocess.Popen', return_value=process) as launch:
            server = start(session, standalone=True)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        arguments = launch.call_args.args[0]
        self.assertIn('--start-maximized', arguments)
        self.assertFalse(any(arg.startswith(('--window-size=', '--window-position=')) for arg in arguments))
        preferences = Path(server.browser_profile.name) / 'Default' / 'Preferences'
        placement = json.loads(preferences.read_text(encoding='utf-8'))['browser']['app_window_placement']
        self.assertEqual(placement['127.0.0.1_/window'],
                         dict(left=-500, top=45, right=550, bottom=725, maximized=True))
        restored = {**bounds, 'x': 50}
        session.configuration({'action': 'browser-window', 'revision': 5, 'bounds': restored, 'maximized': False})
        self.assertEqual(session.browser_window_state(), (restored, False))

    def test_http_browser_pages_load_all_frontend_assets(self):
        import re
        from unittest.mock import patch
        from urllib.error import HTTPError
        from urllib.request import ProxyHandler, Request, build_opener
        from mulimgviewer.browser.app import start

        with patch('webbrowser.open'):
            server = start(self.session)
        self.addCleanup(server.server_close)
        self.addCleanup(server.shutdown)
        origin = 'http://' + server.address
        urlopen = build_opener(ProxyHandler({})).open
        for route in ('/', '/window'):
            with urlopen(origin + route) as response:
                page = response.read()
            assets = re.findall(rb'(?:src|href)="(/assets/[^"]+)"', page)
            self.assertIn(b'/assets/layouts/main_gui.css', assets)
            self.assertIn(b'/assets/dialogs/file_picker.js', assets)
            self.assertIn(b'/assets/dialogs/virtual_index_list.js', assets)
            self.assertEqual(assets[-1], b'/assets/main.js')
            for dialog_id in (b'about', b'catalog', b'sources'):
                self.assertIn(b'<dialog id="' + dialog_id + b'"', page)
            for asset in assets:
                path = asset.decode('ascii')
                with urlopen(origin + path) as response:
                    media_type = 'text/css' if path.endswith('.css') else 'text/javascript'
                    self.assertEqual(response.headers.get_content_type(), media_type)
                    self.assertTrue(response.read())
        with self.assertRaises(HTTPError) as failure:
            urlopen(origin + '/assets/layouts/main_gui.json')
        self.assertEqual(failure.exception.code, 404)
        with self.assertRaises(HTTPError) as failure:
            urlopen(Request(origin + '/assets/main.js', headers={'Host': 'other.invalid'}))
        self.assertEqual(failure.exception.code, 403)

    def test_http_browser_transport_and_view_index(self):
        from unittest.mock import patch
        from urllib.request import Request, build_opener, ProxyHandler
        urlopen = build_opener(ProxyHandler({})).open
        from urllib.error import HTTPError
        import json
        from mulimgviewer.browser.app import start
        s = self.session
        with patch('webbrowser.open'):
            http = start(s)
        self.addCleanup(http.server_close)
        self.addCleanup(http.shutdown)
        origin = 'http://'+http.address
        payload = json.dumps(dict(action='open',paths=[str(ASSETS/'images/source_001')])).encode()
        headers = {'Origin': origin,'X-Viewer':'1','Content-Type':'application/json'}
        with self.assertRaises(HTTPError) as failure:
            urlopen(Request(origin+'/command',payload,{**headers,'Origin':'http://other.invalid'}))
        self.assertEqual(failure.exception.code,403)
        with urlopen(Request(origin+'/command', b'{"action":"index-available"}', headers)) as response:
            self.assertEqual(json.load(response), {'available': False})
        self.assertEqual(s.status_fields()[2][0], 'First select an input')
        with urlopen(Request(origin+'/command',payload,headers)) as response:
            self.assertEqual(response.status,204)
        with urlopen(Request(origin+'/index',b'{"view":2}',headers)) as response:
            listing = json.load(response)
            self.assertGreater(listing['total'], 0)
        payload = json.dumps(dict(action='refresh', settings=dict(row_col='1,2'))).encode()
        with urlopen(Request(origin+'/command', payload, headers)) as response:
            self.assertEqual(response.status, 200)
        payload = json.dumps(dict(action='index-jump', view=2, index=0, context=listing['context'])).encode()
        with self.assertRaises(HTTPError) as failure:
            urlopen(Request(origin+'/command', payload, headers))
        self.assertEqual(failure.exception.code, 400)
        self.assertIn(b'Refresh the index', failure.exception.read())
        self.assertNotIn('X-Viewer-Status', failure.exception.headers)
        invalid_refresh = b'{"action":"refresh","settings":{"row_col":"bad"}}'
        with self.assertRaises(HTTPError) as failure:
            urlopen(Request(origin+'/command', invalid_refresh, headers))
        self.assertEqual(failure.exception.headers['X-Viewer-Status'], '1')
        self.assertEqual(failure.exception.read().decode(), s.status_fields()[2][0])
        import time
        deadline = time.monotonic() + 10
        while time.monotonic() < deadline:
            with urlopen(Request(origin+'/state', headers=headers)) as response:
                if json.load(response)['revision']:
                    break
            time.sleep(.01)
        self.assertIsNotNone(s.frame)
        # Status must remain readable while another request holds the render lock.
        from threading import Event
        from mulimgviewer.src import export_controller
        entered, release = Event(), Event()
        writer = export_controller.write_snapshot
        def gated_write(job):
            job.progress(.42)
            entered.set()
            if not release.wait(10):
                raise RuntimeError('export did not resume')
            return writer(job)
        request = Request(origin+'/export-state', headers=headers)
        output = s.root/'http-export'
        with patch.object(export_controller, 'write_snapshot', gated_write):
            try:
                payload = json.dumps(dict(action='save', directory=str(output), output=0)).encode()
                with urlopen(Request(origin+'/command', payload, headers)) as response:
                    self.assertEqual(response.status, 204)
                self.assertTrue(entered.wait(10))
                with s.lock, urlopen(request, timeout=3) as response:
                    progress = json.load(response)
                    self.assertTrue(progress['active'])
                    self.assertEqual(progress['message'], 'Saving: 42%')

                from concurrent.futures import ThreadPoolExecutor
                waiting = Event()
                wait_for_update = s.wait_for_export_update

                def checked_wait(sequence, *, timeout):
                    waiting.set()
                    return wait_for_update(sequence, timeout=timeout)

                def next_status(after):
                    with urlopen(Request(origin + '/export-state', headers={
                        **headers, 'X-Export-After': str(after),
                    }), timeout=3) as response:
                        return json.load(response)

                with ThreadPoolExecutor(max_workers=1) as workers, \
                        patch.object(s, 'wait_for_export_update', side_effect=checked_wait):
                    with s.lock:
                        paused_update = workers.submit(next_status, progress['sequence'])
                        self.assertTrue(waiting.wait(2))
                        self.assertFalse(paused_update.done())
                        self.assertTrue(s.toggle_export_pause())
                        paused = paused_update.result(timeout=3)
                    self.assertEqual(paused['message'], 'Save: pausing...')
                    self.assertTrue(paused['resumable'])
                    self.assertFalse(s.toggle_export_pause())
                    resumed = next_status(paused['sequence'])
                    self.assertEqual(resumed['message'], 'Saving: resumed')
                    waiting.clear()
                    final_update = workers.submit(next_status, resumed['sequence'])
                    self.assertTrue(waiting.wait(2))
                    release.set()
                    finished = final_update.result(timeout=3)
                    deadline = time.monotonic() + 5
                    while finished['active'] and time.monotonic() < deadline:
                        finished = next_status(finished['sequence'])
            finally:
                release.set()
            s.save_future.result(timeout=10)
        self.assertFalse(finished['active'])
        self.assertGreater(finished['sequence'], progress['sequence'])
        self.assertEqual(finished['message'], 'Save: success')
        self.assertTrue(any(file.is_file() for file in output.rglob('*')))
        self.assertIsNone(wx.GetApp())

    def test_scale_and_aspect_refresh_reuse_video_pipeline(self):
        s = self.session
        s.handle(dict(action='open', paths=[str(ASSETS/'videos')], settings=dict(
            choice_input_mode=1, video_mode=True, row_col='1,2', img_resolution='64,48',
            show_scale='1,1', show_magnifer=True)))
        pipeline, revision = s.video_pipeline, s.revision
        s.handle(dict(action='refresh', settings={'follow_system_scale': True}))
        self.assertEqual(s.revision, revision)
        self.assertTrue(s.snapshot()[0]['follow_system_scale'])
        left, top = map(int,s.manager.xy_grid[0])
        s.handle(dict(action='box', revision=s.revision,
                      points=[left+2,top+2,left+26,top+14]))
        revision = s.revision
        s.handle(dict(action='refresh', settings={'zoom_match_aspect': True}))
        self.assertIs(s.video_pipeline,pipeline)
        self.assertGreater(s.revision,revision)
        self.assertTrue(s.manager.layout_params[12])
        s.manager.crop_points_process(s.boxes)
        x,y,right,bottom = s.manager.crop_points[0][:4]
        self.assertEqual((right-x,bottom-y),(16,12))

        # Layout, quality and a second Refresh must all retain the decoder/cache owner.
        for changes in ({'show_scale': '0.5,0.5'}, {'cache_save_format': 1}, {}):
            s.handle(dict(action='refresh', settings=changes))
            self.assertIs(s.video_pipeline, pipeline)
            self.assertTrue(s.frame.is_file())

    def test_drag_defines_template_and_context_boxes_keep_its_size(self):
        s = self.session
        s.handle(dict(action='open',paths=[str(ASSETS/'images')],settings=dict(
            choice_input_mode=1,row_col='1,2',img_resolution='64,48',show_scale='1,1')))
        def gesture(action, *points):
            left,top = s.manager.xy_grid[0]
            coordinates = [int(value + (left,top)[i%2]) for i,value in enumerate(points)]
            s.handle(dict(action=action,revision=s.revision,points=coordinates))

        gesture('box',3,2,20,13)
        for x,y in ((1,1),(63,47)):
            gesture('select',x,y)
            s.handle(dict(action='create-box',revision=s.revision))
        self.assertEqual([list(box[:4]) for box in s.boxes],
                         [[3,2,20,13],[0,0,17,11],[47,37,64,48]])
        gesture('box',20,23,5,7)
        self.assertEqual([list(box[:4]) for box in s.boxes],[[5,7,20,23]])

    def test_context_box_actions_reject_another_selection_on_the_same_page(self):
        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS / 'images')], settings={
            'choice_input_mode': 1, 'row_col': '1,2', 'img_resolution': '64,48', 'show_scale': '1,1',
        }))
        left, top = map(int, session.manager.xy_grid[0])
        session.commit_canvas_drag(left + 3, top + 4, left + 18, top + 19)
        for action in ('create-box', 'move-box', 'delete-context-box', 'clear-context-boxes'):
            with self.subTest(action=action):
                context = session.press_canvas(left + 10, top + 10, context=True, select_box=True)
                session.press_canvas(left + 25, top + 25, select_box=True)
                before = list(session.boxes)
                self.assertEqual(context['revision'], session.revision)
                with self.assertRaisesRegex(ValueError, 'Right-click'):
                    session.handle(dict(action=action, revision=context['revision'],
                                        selection_revision=context['selection_revision']))
                self.assertEqual(session.boxes, before)
                self.assertEqual(session.status_fields()[2][0], 'Right-click the image again')
        blank = session.press_canvas(-1, -1, context=True)
        session.handle(dict(action='clear-context-boxes', revision=blank['revision'],
                            selection_revision=blank['selection_revision']))
        self.assertFalse(session.boxes)

    def test_canvas_actions_share_box_selection_without_applying_pending_settings(self):
        session = self.session
        session.handle(dict(action='open', paths=[str(ASSETS / 'images')], settings={
            'choice_input_mode': 1, 'row_col': '1,2', 'box_position': 1, 'show_original': True,
            'show_scale': '1,1', 'img_resolution': '64,48', 'checkBox_auto_draw_color': True,
        }))
        left, top = map(int, session.manager.xy_grid[0])
        session.handle(dict(action='box', revision=session.revision,
                            points=[left+3, top+4, left+18, top+19]))
        session.handle(dict(action='select', revision=session.revision,
                            points=[left+10, top+10], select_box=True))
        self.assertEqual(session.selected_box, 0)
        self.assertFalse(session.options['select_img_box'])
        self.assertIn('Box 1/1', session.status_fields()[1][0])
        box = list(session.boxes[0])
        session.handle(dict(action='nudge-box', dx=1, dy=0, select_box=True))
        session.handle(dict(action='nudge-box', dx=0, dy=1, accelerated=True, select_box=True))
        self.assertEqual(list(session.boxes[0][:4]), [box[0]+1, box[1]+5, box[2]+1, box[3]+5])
        colour = [18, 52, 86, 255]
        self.assertEqual(session.handle(dict(action='recolour-box', colour=colour, select_box=True)),
                         {'checkBox_auto_draw_color': False})
        self.assertEqual(session.box_colours, [tuple(colour)])
        context = session.handle(dict(action='select', revision=session.revision,
                                      points=[-1, -1], context=True, select_box=True))
        self.assertIsNone(context['slot'])
        self.assertEqual(context['boxes'], 1)
        session.handle(dict(action='box-selection', enabled=False))
        self.assertNotIn('Box 1/1', session.status_fields()[1][0])
        session.handle(dict(action='clear', gesture='double-click', select_box=True))
        self.assertEqual(len(session.boxes), 1)
        with self.assertRaisesRegex(ValueError, 'Right-click'):
            session.handle(dict(action='delete-context-box', revision=session.revision - 1))
        self.assertEqual(len(session.boxes), 1)
        session.handle(dict(action='select', revision=session.revision, points=[left+10, top+10],
                            select_box=True, context=True))
        result = session.handle(dict(action='delete-context-box', revision=session.revision))
        self.assertEqual(result, {'box_position': session.defaults['box_position']})
        self.assertFalse(session.boxes)

    def test_custom_page_box_selection_and_background_export(self):
        s = self.session
        s.handle(dict(action='open',paths=[str(ASSETS/'images')],settings=dict(
            choice_input_mode=1,row_col='1,2',show_custom_func=True,save_format=1,cache_save_format=1)))
        s.handle(dict(action='next'))
        s.handle(dict(action='box',revision=s.revision,points=[3,3,18,18]))
        s.handle(dict(action='refresh',settings={'gap':'2,2,2,2,2,2,2,2,2,2'}))
        self.assertEqual((s.snapshot()[0]['page'],len(s.boxes)),(2,1))
        destination = s.root/'out'
        s.handle(dict(action='save',directory=str(destination),output=6))
        s.save_future.result(timeout=30)
        self.assertFalse(s.saving)
        self.assertEqual(s.save_status, 'Save: success')
        self.assertTrue(list(destination.glob('image/composed/*.png')))
        self.assertEqual(len(list(destination.glob('image/algorithms/original/select_images/*/*.png'))),2)
        self.assertTrue(list(destination.glob('image/algorithms/*/magnifier_images/*/*.png')))
        s.handle(dict(action='refresh',settings={'auto_save_all':True}))
        picks = s.root/'picks'
        s.handle(dict(action='save',directory=str(picks),output=6,selection_only=True))
        s.save_future.result(timeout=30)
        self.assertEqual(len(list(picks.glob('image/algorithms/original/select_images/*/*.png'))),2)
        self.assertFalse((picks/'image/composed').exists())
        self.assertIsNone(wx.GetApp())


if __name__ == '__main__':
    unittest.main()
