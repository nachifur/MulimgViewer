"""Loopback HTTP transport for MulimgViewer sessions."""
from concurrent.futures import CancelledError, TimeoutError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from string import Template
from tempfile import SpooledTemporaryFile, TemporaryDirectory
from time import monotonic, sleep
import json
import os
import shutil
import subprocess
import sys
import threading
import webbrowser
from urllib.parse import urlsplit
from uuid import uuid4

from ..src.waitable_timer import WaitableTimer

from .. import __version__
from ..src.index_model import index_export_path
from ..src.source_drop import dropped_path_text, dropped_source
from ..src.utils import get_resource_path, latest_release_tag, startup_image_source


def _standalone_browser():
    names = ('google-chrome', 'google-chrome-stable', 'chromium', 'chromium-browser', 'microsoft-edge',
             'microsoft-edge-stable', 'chrome', 'msedge')
    for name in names:
        executable = shutil.which(name)
        if executable:
            return executable
    if sys.platform == 'win32':
        roots = [Path(os.environ[name]) for name in ('ProgramFiles', 'ProgramFiles(x86)', 'LOCALAPPDATA')
                 if os.environ.get(name)]
        executables = ('Google/Chrome/Application/chrome.exe', 'Microsoft/Edge/Application/msedge.exe',
                       'Chromium/Application/chrome.exe')
    elif sys.platform == 'darwin':
        roots = [Path('/Applications'), Path.home() / 'Applications']
        executables = tuple(f'{name}.app/Contents/MacOS/{name}'
                            for name in ('Google Chrome', 'Microsoft Edge', 'Chromium'))
    else:
        return None
    return next((str(root / executable) for root in roots for executable in executables
                 if (root / executable).is_file()), None)


class ViewerServer(ThreadingHTTPServer):
    tab_close_grace = 2.0

    def __init__(self, address, handler, session, tab_session_factory):
        super().__init__(address, handler)
        self.browser_process = None
        self.browser_profile = None
        self.available_update = None
        self.track_browser_tabs = False
        self._tabs = set()
        self._closed_tabs = set()
        self._tab_exit = None
        self._tab_condition = threading.Condition()
        self.index_views = {}
        self.index_searches = {}
        self.index_views_lock = threading.Lock()
        self._primary_session = session
        self._tab_session_factory = tab_session_factory
        self._primary_claimed = False
        self._tab_sessions = {}

    def session_for_tab(self, token):
        if self._tab_session_factory is None or not token:
            return self._primary_session
        with self._tab_condition:
            if token in self._closed_tabs:
                return None
            session = self._tab_sessions.get(token)
            if session is None:
                if self._primary_claimed:
                    session = self._tab_session_factory()
                    session.asynchronous = True
                else:
                    session = self._primary_session
                    self._primary_claimed = True
                self._tab_sessions[token] = session
            return session

    def close_tab_session(self, token):
        self.note_browser_tab(token, closed=True)
        if self._tab_session_factory is None or not token:
            return
        with self._tab_condition:
            self._closed_tabs.add(token)
            session = self._tab_sessions.pop(token, None)
        if session is None:
            return
        with self.index_views_lock:
            for key in [key for key in self.index_views if key[0] is session]:
                self.index_views.pop(key).set()
                self.index_searches.pop(key, None)
        session.close(wait=False, remove_cache=True)

    def open_window(self, url):
        executable = _standalone_browser()
        if executable is None:
            return False
        try:
            bounds, maximized = self._primary_session.browser_window_state()
        except (OSError, ValueError, TypeError):
            bounds, maximized = None, False
        profile = TemporaryDirectory(prefix='mulimg-browser-')
        app_url = url + 'window'
        arguments = [executable, '--app=' + app_url, '--user-data-dir=' + profile.name,
                     '--disable-background-mode', '--no-first-run', '--no-default-browser-check']
        try:
            if maximized:
                arguments.append('--start-maximized')
                if bounds:
                    # Chromium forces a normal window when size or position is
                    # passed on the command line. Seed the isolated app profile
                    # so a later unmaximize still restores the saved rectangle.
                    origin = urlsplit(app_url)
                    app = f'{origin.hostname}_{origin.path}'
                    placement = dict(left=bounds['x'], top=bounds['y'], right=bounds['x'] + bounds['w'],
                                     bottom=bounds['y'] + bounds['h'], maximized=True)
                    default_profile = Path(profile.name) / 'Default'
                    default_profile.mkdir()
                    (default_profile / 'Preferences').write_text(json.dumps({
                        'browser': {'app_window_placement': {app: placement}}
                    }), encoding='utf-8')
            elif bounds:
                arguments.extend((f"--window-size={bounds['w']},{bounds['h']}",
                                  f"--window-position={bounds['x']},{bounds['y']}"))
            self.browser_process = subprocess.Popen(
                arguments,
                stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            profile.cleanup()
            return False
        self.browser_profile = profile
        return True

    def note_browser_tab(self, token, *, closed=False):
        if not self.track_browser_tabs or not token:
            return
        with self._tab_condition:
            if closed:
                self._closed_tabs.add(token)
                if token not in self._tabs:
                    return
                self._tabs.remove(token)
                if not self._tabs:
                    self._tab_exit = monotonic() + self.tab_close_grace
            elif token not in self._closed_tabs:
                if token in self._tabs:
                    return
                self._tabs.add(token)
                self._tab_exit = None
            self._tab_condition.notify_all()

    def wait_for_window(self):
        if self.browser_process is not None:
            self.browser_process.wait()
            return
        with self._tab_condition:
            while self._tab_exit is None or self._tab_exit > monotonic():
                timeout = None if self._tab_exit is None else max(0, self._tab_exit - monotonic())
                self._tab_condition.wait(timeout)

    def server_close(self):
        with self.index_views_lock:
            for view in self.index_views.values():
                view.set()
            self.index_views.clear()
            self.index_searches.clear()
        super().server_close()
        if self._tab_session_factory is not None:
            with self._tab_condition:
                sessions = [session for session in self._tab_sessions.values() if session is not self._primary_session]
                self._tab_sessions.clear()
            for session in sessions:
                session.close()
        process, self.browser_process = self.browser_process, None
        profile, self.browser_profile = self.browser_profile, None
        try:
            if process is not None and process.poll() is None:
                process.terminate()
                try:
                    process.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    process.kill()
                    process.wait()
        finally:
            if profile is not None:
                try:
                    profile.cleanup()
                except OSError as error:
                    print(f'Unable to remove temporary browser profile: {error}', flush=True)


def start(session, *, standalone=False, input_path=None, check_updates=False, tab_session_factory=None):
    primary_session = session
    session.asynchronous = True
    ui_directory = Path(__file__).with_name('ui')
    layouts = ui_directory / 'layouts'
    template = Template((layouts / 'main_gui.html').read_text(encoding='utf-8'))
    fragments = {name: (layouts / f'{name}.html').read_text(encoding='utf-8')
                 for name in ('about_gui', 'index_table_gui', 'source_selection_gui')}
    html = template.substitute(fragments).encode('utf-8')
    asset_types = {'.css': 'text/css; charset=utf-8', '.js': 'text/javascript; charset=utf-8'}
    assets = {
        f'/assets/{path.relative_to(ui_directory).as_posix()}': (path.read_bytes(), asset_types[path.suffix])
        for path in ui_directory.rglob('*')
        if path.is_file() and path.suffix in asset_types
    }
    source = startup_image_source(input_path)
    initial_options = {'choice_input_mode': 0, 'video_mode': False} if source is not None else {}
    initial_input = None
    initial_revision = None

    class Handler(BaseHTTPRequestHandler):
        protocol_version = 'HTTP/1.1'
        deadline_timer = None
        deadline_timer_unavailable = False

        def handle(self):
            try:
                super().handle()
            except ConnectionError:
                # A closed tab can reset an idle keep-alive socket between requests.
                self.close_connection = True
            finally:
                if self.deadline_timer is not None:
                    self.deadline_timer.release()

        def wait_until_playback_deadline(self, seconds):
            if os.name != 'nt':
                sleep(seconds)
                return True
            if not self.deadline_timer_unavailable and self.deadline_timer is None:
                try:
                    self.deadline_timer = WaitableTimer()
                except (AttributeError, OSError):
                    self.deadline_timer_unavailable = True
            # Older Windows versions can keep using the browser's timer.
            return self.deadline_timer is not None and self.deadline_timer.wait_for(seconds)
        disable_nagle_algorithm = True
        timeout = 15

        def reply(self, status, content=b'', kind='text/plain', filename=None, *, in_status=False, command_state=None):
            receipt = getattr(self, '_command_receipt', None)
            if receipt is not None:
                receipt[0].finish(receipt[1], status, content, kind, in_status)
            self.send_response(status)
            self.send_header('Content-Type', kind)
            self.send_header('Content-Length', str(len(content)))
            if filename:
                self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
            self.send_header('Cache-Control', 'no-store')
            self.send_header('X-Frame-Options', 'DENY')
            self.send_header('X-Content-Type-Options', 'nosniff')
            if in_status:
                self.send_header('X-Viewer-Status', '1')
            if command_state is not None:
                self.send_header('X-Viewer-Command-State', command_state)
            self.end_headers()
            self.wfile.write(content)

        def reply_file(self, path, kind, *, filename=None):
            with open(path, 'rb') as source:
                self.send_response(200)
                self.send_header('Content-Type', kind)
                self.send_header('Content-Length', str(os.fstat(source.fileno()).st_size))
                self.send_header('Cache-Control', 'no-store')
                self.send_header('X-Content-Type-Options', 'nosniff')
                if filename:
                    self.send_header('Content-Disposition', f'attachment; filename="{filename}"')
                self.end_headers()
                shutil.copyfileobj(source, self.wfile)

        def local(self):
            return self.headers.get('Host') == self.server.address

        def allowed(self):
            return self.local() and self.headers.get('X-Viewer') == '1'

        def do_GET(self):
            if self.path == '/app-icon.svg' and self.local():
                return self.reply(200, (Path(__file__).resolve().parents[1] / 'mulimgviewer.svg').read_bytes(), 'image/svg+xml')
            if self.path == '/flip-cursor.png' and self.local():
                return self.reply_file(get_resource_path('images/flip_cursor.png'), 'image/png')
            if self.path in ('/', '/window') and self.local():
                return self.reply(200, html, 'text/html; charset=utf-8')
            if self.path.startswith('/assets/') and self.local():
                asset = assets.get(self.path)
                return self.reply(200, *asset) if asset is not None else self.reply(404)
            if not self.allowed():
                return self.reply(403)
            tab = self.headers.get('X-Viewer-Tab')
            try:
                session = self.server.session_for_tab(tab)
                if session is None:
                    return self.reply(410)
                if self.path in ('/layout', '/state'):
                    self.server.note_browser_tab(tab)
                if self.path == '/export-state':
                    previous = self.headers.get('X-Export-After')
                    if previous is not None:
                        session.wait_for_export_update(int(previous), timeout=15)
                        if session.is_closed:
                            return self.reply(204)
                    return self.reply(200, json.dumps(session.localized_export_state()).encode(), 'application/json')
                if self.path == '/power-tooltip':
                    previous = self.headers.get('X-Performance-After')
                    if previous is None:
                        return self.reply(200, session.resource_tip().encode(), 'text/plain; charset=utf-8')
                    sequence = session.wait_for_performance_update(int(previous), timeout=15)
                    if session.is_closed:
                        return self.reply(204)
                    data = dict(sequence=sequence, text=session.resource_tip())
                    return self.reply(200, json.dumps(data).encode(), 'application/json')
                if self.path == '/layout':
                    return self.reply(200, json.dumps(session.form_layout()).encode(), 'application/json')
                if self.path == '/settings':
                    return self.reply(200, json.dumps(session.call(session.fields)).encode(), 'application/json')
                if self.path == '/state':
                    revision = self.headers.get('X-Presented')
                    try:
                        duration = float(self.headers.get('X-Display-Seconds', ''))
                    except ValueError:
                        duration = None
                    if duration is not None and not 0 <= duration <= 60:
                        duration = None
                    wait_for_frame = self.headers.get('X-Wait-Frame') == '1'
                    if wait_for_frame:
                        # Recheck after clearing the signal so a completed
                        # frame cannot be lost between the poll and the wait.
                        session.video_notice.clear()
                        session.image_notice.clear()

                    def read_state(display_seconds=None):
                        state = session.presented_state(revision, display_seconds=display_seconds)
                        if session is primary_session and initial_input is not None:
                            state['startup_pending'] = not initial_input.done()
                            if (not state['startup_pending'] and not initial_input.cancelled()
                                    and initial_input.exception() is None
                                    and state['input_revision'] == initial_revision):
                                state['startup_controls'] = initial_options
                        return state

                    state = session.call(lambda: read_state(duration))
                    if (wait_for_frame and state['playing'] and not state['waiting']
                            and not state['awaiting_presentation'] and str(state['revision']) == revision
                            and 0 < state['wait'] <= .040):
                        # The acknowledgement arrived before the next deadline.
                        # Keep this request open until that deadline, avoiding a
                        # browser timer and another HTTP round trip per page.
                        if self.wait_until_playback_deadline(state['wait']):
                            state = session.call(read_state)
                    if wait_for_frame and state['waiting']:
                        # Keep the GUI and command handlers independent of
                        # this bounded wait by releasing the session lock.
                        notice = session.video_notice if state['mode'] == 'Video' else session.image_notice
                        if notice.wait(.040):
                            state = session.call(read_state)
                    state['available_update'] = self.server.available_update
                    return self.reply(200, json.dumps(state).encode(), 'application/json')
                if self.path.startswith('/pixel/'):
                    _, _, revision, x, y = self.path.split('/')
                    result = session.published_canvas_pixel(revision, int(x), int(y))
                    return self.reply(200, json.dumps(result).encode(), 'application/json')
                if self.path.startswith('/tile/'):
                    _, _, revision, x, y = self.path.split('/')
                    return self.reply(200, session.published_canvas_tile(revision, int(x), int(y)), 'image/png')
                if self.path.startswith('/frame/'):
                    path = session.call(lambda: session.published_canvas_file(self.path[len('/frame/'):]))
                    if path:
                        kind = 'image/png' if path.suffix.lower() == '.png' else 'image/jpeg'
                        return self.reply_file(path, kind)
            except FileNotFoundError:
                pass  # Cache eviction between state lookup and opening the image.
            except ValueError as error:
                return self.reply(400, str(error).encode())
            except (TimeoutError, RuntimeError, MemoryError, OSError) as error:
                if isinstance(error, ConnectionError):
                    return
                return self.reply(503, str(error).encode())
            self.reply(404)

        def read_request_body(self, size, chunk_size):
            # Keep the receiving buffer small, even when a local viewer sends a large document.
            with SpooledTemporaryFile(max_size=chunk_size, mode='w+b') as stream:
                while size:
                    chunk = self.rfile.read(min(size, chunk_size))
                    if not chunk:
                        self.close_connection = True
                        raise ValueError('Incomplete request body')
                    stream.write(chunk)
                    size -= len(chunk)
                stream.seek(0)
                return stream.read()

        def read_source_list(self, size, metadata_limit):
            header = self.rfile.readline(min(size, metadata_limit + 1))
            if not header.endswith(b'\n') or len(header) > metadata_limit:
                self.close_connection = True
                raise ValueError('Invalid source list metadata')
            try:
                data = json.loads(header)
                if not isinstance(data, dict):
                    raise ValueError('Invalid source list metadata')
                data['manual_text'] = self.read_request_body(size - len(header), metadata_limit).decode('utf-8')
            except (ValueError, OSError):
                self.close_connection = True
                raise
            data['action'] = 'open'
            data.pop('paths', None)
            return data

        def do_POST(self):
            action = session = None
            self._command_receipt = None
            try:
                try:
                    size = int(self.headers.get('Content-Length', '0'))
                except ValueError:
                    size = 0
                standard_limit = 64 * 1024
                size_limit = 8 * 1024 * 1024 if self.path in ('/command', '/configuration') else standard_limit
                if not self.allowed() or self.headers.get('Origin') != 'http://'+self.server.address:
                    self.close_connection = True
                    return self.reply(403)
                if self.headers.get('Transfer-Encoding') or size <= 0:
                    self.close_connection = True
                    return self.reply(400)
                source_list = self.path == '/open-sources'
                declared_action = self.headers.get('X-Viewer-Action')
                extended_actions = {
                    '/configuration': ('draft', 'save', 'export-file'),
                    '/command': ('open', 'open-dropped', 'open-parallel-list', 'refresh', 'zoom-display', 'export-button', 'inject'),
                }
                streaming = size > size_limit and declared_action in extended_actions.get(self.path, ())
                if not source_list and size > size_limit and not streaming:
                    self.close_connection = True
                    return self.reply(413, b'Request body is too large')
                if self.path not in ('/command','/command-result','/open-sources','/index','/files','/language',
                                     '/preferences','/algorithms','/configuration','/tab-close'):
                    self.close_connection = True
                    return self.reply(404)
                if source_list:
                    data = self.read_source_list(size, standard_limit)
                else:
                    body = self.read_request_body(size, standard_limit) if streaming else self.rfile.read(size)
                    data = json.loads(body)
                if not isinstance(data,dict):
                    return self.reply(400)
                if not source_list and size > standard_limit:
                    action = data.get('action')
                    if streaming and action != declared_action:
                        return self.reply(413, b'Request body is too large')
                    carries_settings = (
                        (self.path == '/configuration' and action in ('draft', 'save', 'export-file')
                         and isinstance(data.get('output'), dict))
                        or (self.path == '/command'
                            and ((action in ('open-dropped', 'open-parallel-list', 'refresh', 'zoom-display', 'export-button')
                                  and isinstance(data.get('settings'), dict))
                                 or (action == 'inject' and isinstance(data.get('title'), str))))
                    )
                    if not carries_settings and not (self.path == '/command' and action == 'open'):
                        return self.reply(413, b'Request body is too large')
                tab = self.headers.get('X-Viewer-Tab')
                session = self.server.session_for_tab(tab)
                if session is None:
                    return self.reply(204 if self.path == '/tab-close' else 410)
                if self.path == '/tab-close':
                    draft = data.get('draft')
                    geometry = data.get('geometry')
                    try:
                        if draft is not None:
                            if not isinstance(draft, dict) or draft.get('action') != 'draft':
                                return self.reply(400)
                            session.call(lambda: session.configuration(draft, tab=tab))
                        if geometry is not None:
                            if not isinstance(geometry, dict):
                                return self.reply(400)
                            session.call(lambda: session.save_browser_window_bounds(geometry))
                    finally:
                        self.server.close_tab_session(tab)
                    return self.reply(204)
                if self.path == '/configuration':
                    result = session.call(lambda: session.configuration(data, tab=tab))
                    return self.reply(200, json.dumps(result).encode(), 'application/json')
                if self.path == '/algorithms':
                    return self.reply(200,json.dumps(session.call(lambda:session.algorithms(data))).encode(),'application/json')
                if self.path == '/preferences':
                    result = session.call(lambda: session.preferences(data))
                    return self.reply(200,json.dumps(result).encode(),'application/json')
                if self.path in ('/files','/language'):
                    if self.path == '/files':
                        result = session.files(data)
                    else:
                        result = session.call(lambda: session.translations(data.get('code')))
                    return self.reply(200,json.dumps(result).encode(),'application/json')
                if self.path == '/index':
                    return self.index_request(session, data)
                if self.path == '/command-result':
                    state, reply = session.command_receipts.read(data.get('id'))
                    if reply is None:
                        return self.reply(200, command_state=state)
                    status, content, kind, in_status = reply
                    return self.reply(status, content, kind, in_status=in_status, command_state=state)
                action = data['action']
                identifier = self.headers.get('X-Viewer-Command')
                if identifier is not None:
                    session.command_receipts.begin(identifier)
                    self._command_receipt = session.command_receipts, identifier
                if action in ('open', 'open-dropped', 'open-parallel-list'):
                    listing = data['path'] if action == 'open-parallel-list' else None
                    settings, paths = data.get('settings', {}), data.get('paths')
                    if action == 'open-dropped':
                        paths = dropped_path_text(data['text'], uri_list=data.get('uri_list') is True)
                        mode, video, sources = dropped_source(paths, settings['choice_input_mode'], settings['video_mode'])
                        paths = [str(path) for path in sources]
                        settings = {**settings, 'choice_input_mode': mode, 'video_mode': video}
                    pending = session.submit_load(paths, settings,
                                                  parallel_list=listing, manual_text=data.get('manual_text'),
                                                  include_playback=data.get('input_feedback') is True)
                    try:
                        result = pending.result()
                        if action == 'open-dropped':
                            result = {**(result or {}), 'input_mode': mode}
                    except CancelledError:
                        raise RuntimeError('Source selection is no longer active') from None
                elif action in ('refresh', 'zoom-display'):
                    pending = session.submit_refresh_command(data)
                    try:
                        result = session.refresh_feedback(pending.result())
                    except CancelledError:
                        raise RuntimeError('Refresh is no longer active') from None
                else:
                    def command():
                        previous = getattr(session, '_canvas_edit_completion', None)
                        result = session.handle(data)
                        pending = getattr(session, '_canvas_edit_completion', None)
                        return result, pending if pending is not previous else None
                    result, pending = session.call(command)
                    if pending is not None:
                        pending.result()  # Wait outside the session lock until the edit actually commits.
                if result is not None:
                    return self.reply(200, json.dumps(result).encode(), 'application/json')
                return self.reply(204)
            except ConnectionError:
                return
            except CancelledError:
                try:
                    message = b'Index search canceled' if self.path == '/index' and 'search' in data else b'Index export canceled'
                    return self.reply(409, message)
                except ConnectionError:
                    return  # The browser may have already aborted the download.
            except (KeyError,ValueError,TypeError,OSError,IndexError,AttributeError) as error:
                return self.command_error(session, 400, action, error)
            except (TimeoutError,RuntimeError) as error:
                return self.command_error(session, 503, action, error)
            except Exception as error:
                return self.reply(500,str(error).encode())
            finally:
                if self._command_receipt is not None:
                    cache, identifier = self._command_receipt
                    cache.abandon(identifier)
                    self._command_receipt = None

        def command_error(self, session, status, action, error):
            reports_status = self.path in ('/configuration', '/language', '/preferences') or action in (
                'open', 'open-dropped', 'open-parallel-list', 'refresh', 'zoom-display', 'save-parallel-list', 'inject',
                'canvas-press', 'rotate', 'flip', 'move-box', 'create-box', 'delete-context-box', 'clear-context-boxes')
            in_status = reports_status and session is not None and session.call(lambda: session.has_status_error(error))
            return self.reply(status, str(error).encode(), 'text/plain; charset=utf-8', in_status=in_status)

        def index_request(self, session, data):
            scope = data.get('scope')
            token = (session, scope) if scope is not None else None
            if data.get('open_view'):
                scope = uuid4().hex
                with self.server.index_views_lock:
                    self.server.index_views[session, scope] = threading.Event()
                return self.reply(200, json.dumps({'scope': scope}).encode(), 'application/json')
            if data.get('close_view'):
                with self.server.index_views_lock:
                    view = self.server.index_views.pop(token, None)
                    self.server.index_searches.pop(token, None)
                    if view is not None:
                        view.set()
                return self.reply(204)
            with self.server.index_views_lock:
                view = self.server.index_views.get(token)
            if token is not None and view is None:
                return self.reply(409, b'Index view is closed')
            cancel = view.is_set if view is not None else None
            if data.get('validate_context'):
                session.call(lambda: session.validate_index_context(data.get('context')))
                return self.reply(204)
            if data.get('cancel_search') or ('search' in data and 'search_revision' in data):
                revision = data.get('search_revision')
                if view is None or type(revision) is not int or revision < 1:
                    raise ValueError('Invalid index search revision')
                with self.server.index_views_lock:
                    if self.server.index_views.get(token) is not view:
                        return self.reply(409, b'Index view is closed')
                    previous = self.server.index_searches.get(token)
                    if previous is not None and revision <= previous[0]:
                        if data.get('cancel_search'):
                            return self.reply(204)
                        raise CancelledError()
                    if previous is not None:
                        previous[1].set()
                    cancelled_search = threading.Event()
                    self.server.index_searches[token] = (revision, cancelled_search)
                if data.get('cancel_search'):
                    return self.reply(204)
                cancel = lambda: view.is_set() or cancelled_search.is_set()
            if data.get('automatic_export'):
                path = session.export_dataset_index(data.get('context'), cancel=cancel)
                return self.reply(200, json.dumps({'path': str(path) if path else None}).encode(),
                                  'application/json')
            if data.get('save_workbook') or data.get('preview_workbook'):
                path = index_export_path(data['directory'], data['name'])
                if data.get('preview_workbook'):
                    session.call(lambda: session.validate_index_context(data.get('context')))
                    result = {'path': str(path), 'exists': path.exists()}
                    return self.reply(200, json.dumps(result).encode(), 'application/json')
                try:
                    session.export_index_workbook(path, int(data['view']), data.get('context'),
                                                  cancel=cancel, overwrite=data.get('overwrite') is True)
                except FileExistsError:
                    result = {'path': str(path), 'exists': True}
                else:
                    result = {'path': str(path), 'exists': False}
                return self.reply(200, json.dumps(result).encode(), 'application/json')
            if data.get('export'):
                with TemporaryDirectory(prefix='mulimg-index-') as work:
                    path = session.index(data, export_directory=work, cancel=cancel)
                    return self.reply_file(path, 'application/vnd.openxmlformats-officedocument.spreadsheetml.sheet',
                                           filename=path.name)
            result = session.index(data, cancel=cancel)
            return self.reply(200, json.dumps(result).encode(), 'application/json')

        def log_message(self, *args):
            pass

    server = ViewerServer(('127.0.0.1',0), Handler, session, tab_session_factory)
    server.address = '127.0.0.1:'+str(server.server_port)
    url = 'http://'+server.address+'/'
    print('MulimgViewer Web:',url,flush=True)
    if source is not None:
        initial_revision = session.input_revision + 1
        initial_input = session.submit_load([str(source)], initial_options)
    if check_updates:
        def check_release():
            server.available_update = latest_release_tag(__version__)

        threading.Thread(target=check_release, daemon=True, name='check-release').start()
    threading.Thread(target=server.serve_forever, daemon=True).start()
    if not standalone or not server.open_window(url):
        server.track_browser_tabs = standalone
        if standalone:
            print('Independent window unavailable. Opening the default browser.', flush=True)
        webbrowser.open(url)
    return server
