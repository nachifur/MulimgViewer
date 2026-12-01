"""Loopback HTTP transport for MulimgViewer sessions."""
from concurrent.futures import CancelledError, TimeoutError
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from tempfile import TemporaryDirectory
from time import monotonic
import json
import os
import shutil
import subprocess
import sys
import threading
import webbrowser
from uuid import uuid4

from .. import __version__
from ..src.index_model import index_export_path
from ..src.utils import latest_release_tag, startup_image_source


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

    def __init__(self, address, handler):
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

    def open_window(self, url):
        executable = _standalone_browser()
        if executable is None:
            return False
        profile = TemporaryDirectory(prefix='mulimg-browser-')
        try:
            self.browser_process = subprocess.Popen(
                [executable, '--app=' + url + 'window', '--user-data-dir=' + profile.name,
                 '--disable-background-mode', '--no-first-run', '--no-default-browser-check'],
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


def start(session, *, standalone=False, input_path=None, check_updates=False):
    session.asynchronous = True
    html = Path(__file__).with_name('browser.html').read_bytes()
    source = startup_image_source(input_path)
    initial_options = {'choice_input_mode': 0, 'video_mode': False} if source is not None else {}
    initial_input = None

    class Handler(BaseHTTPRequestHandler):
        def reply(self, status, content=b'', kind='text/plain', filename=None, *, in_status=False):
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
            if self.path in ('/', '/window') and self.local():
                return self.reply(200, html, 'text/html; charset=utf-8')
            if not self.allowed():
                return self.reply(403)
            if self.path in ('/layout', '/state'):
                self.server.note_browser_tab(self.headers.get('X-Viewer-Tab'))
            try:
                if self.path == '/export-state':
                    previous = self.headers.get('X-Export-After')
                    if previous is not None:
                        session.wait_for_export_update(int(previous), timeout=15)
                        if session.closed.is_set():
                            return self.reply(204)
                    return self.reply(200, json.dumps(session.localized_export_state()).encode(), 'application/json')
                if self.path == '/power-tooltip':
                    previous = self.headers.get('X-Performance-After')
                    if previous is None:
                        return self.reply(200, session.resource_tip().encode(), 'text/plain; charset=utf-8')
                    sequence = session.wait_for_performance_update(int(previous), timeout=15)
                    if session.closed.is_set():
                        return self.reply(204)
                    data = dict(sequence=sequence, text=session.resource_tip())
                    return self.reply(200, json.dumps(data).encode(), 'application/json')
                if self.path == '/layout':
                    return self.reply(200, json.dumps(session.form_layout()).encode(), 'application/json')
                if self.path == '/settings':
                    def read_fields():
                        fields = session.fields()
                        if initial_input is not None and not initial_input.done():
                            for field in fields:
                                if field['name'] in initial_options:
                                    field['value'] = initial_options[field['name']]
                        return fields

                    return self.reply(200, json.dumps(session.call(read_fields)).encode(), 'application/json')
                if self.path == '/state':
                    revision = self.headers.get('X-Presented')
                    try:
                        duration = float(self.headers.get('X-Display-Seconds', ''))
                    except ValueError:
                        duration = None
                    if duration is not None and not 0 <= duration <= 60:
                        duration = None
                    state = session.call(lambda: session.presented_state(revision, display_seconds=duration))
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

        def do_POST(self):
            action = None
            try:
                size = int(self.headers.get('Content-Length', '0'))
                if not 0 < size <= 65536:
                    return self.reply(400)
                payload = self.rfile.read(size)
                if not self.allowed() or self.headers.get('Origin') != 'http://'+self.server.address:
                    return self.reply(403)
                if self.path not in ('/command','/index','/files','/language','/preferences','/algorithms','/configuration','/tab-close'):
                    return self.reply(404)
                data = json.loads(payload)
                if not isinstance(data,dict):
                    return self.reply(400)
                if self.path == '/tab-close':
                    tab = self.headers.get('X-Viewer-Tab')
                    draft = data.get('draft')
                    try:
                        if draft is not None:
                            if not isinstance(draft, dict) or draft.get('action') != 'draft':
                                return self.reply(400)
                            session.call(lambda: session.configuration(draft, tab=tab))
                    finally:
                        self.server.note_browser_tab(tab, closed=True)
                    return self.reply(204)
                if self.path == '/configuration':
                    tab = self.headers.get('X-Viewer-Tab')
                    result = session.call(lambda: session.configuration(data, tab=tab))
                    return self.reply(200, json.dumps(result).encode(), 'application/json')
                if self.path == '/algorithms':
                    return self.reply(200,json.dumps(session.call(lambda:session.algorithms(data))).encode(),'application/json')
                if self.path == '/preferences':
                    def update():
                        result = session.preferences(data)
                        if data:
                            session.persist()
                        return result
                    return self.reply(200,json.dumps(session.call(update)).encode(),'application/json')
                if self.path in ('/files','/language'):
                    if self.path == '/files':
                        result = session.files(data)
                    else:
                        result = session.call(lambda: session.translations(data.get('code')))
                    return self.reply(200,json.dumps(result).encode(),'application/json')
                if self.path == '/index':
                    return self.index_request(data)
                action = data['action']
                if action in ('open', 'open-parallel-list'):
                    listing = data['path'] if action == 'open-parallel-list' else None
                    pending = session.submit_load(data.get('paths'), data.get('settings', {}),
                                                  parallel_list=listing, manual_text=data.get('manual_text'))
                    try:
                        result = pending.result()
                    except CancelledError:
                        raise RuntimeError('Source selection is no longer active') from None
                elif action in ('refresh', 'zoom-display'):
                    zoom = action == 'zoom-display'
                    direction = data['direction'] if zoom else None
                    if zoom and direction is None:
                        raise ValueError('Invalid zoom direction')
                    pending = session.submit_refresh(
                        data['settings'], page=data.get('page'), magnifier=data.get('magnifier'),
                        interval_edited=bool(data.get('interval_edited')),
                        zoom_direction=direction, accelerated=data.get('accelerated', False))
                    try:
                        result = session.refresh_feedback(pending.result())
                    except CancelledError:
                        raise RuntimeError('Refresh is no longer active') from None
                else:
                    result = session.call(lambda: session.handle(data))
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
                return self.command_error(400, action, error)
            except (TimeoutError,RuntimeError) as error:
                return self.command_error(503, action, error)
            except Exception as error:
                return self.reply(500,str(error).encode())

        def command_error(self, status, action, error):
            reports_status = self.path in ('/configuration', '/language') or action in (
                'open', 'open-parallel-list', 'refresh', 'zoom-display', 'save-parallel-list', 'inject',
                'canvas-press', 'rotate', 'flip', 'move-box', 'create-box', 'delete-context-box', 'clear-context-boxes')
            in_status = reports_status and session.call(lambda: session.has_status_error(error))
            return self.reply(status, str(error).encode(), 'text/plain; charset=utf-8', in_status=in_status)

        def index_request(self, data):
            token = data.get('scope')
            if data.get('open_view'):
                token = uuid4().hex
                with self.server.index_views_lock:
                    self.server.index_views[token] = threading.Event()
                return self.reply(200, json.dumps({'scope': token}).encode(), 'application/json')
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

    server = ViewerServer(('127.0.0.1',0), Handler)
    server.address = '127.0.0.1:'+str(server.server_port)
    url = 'http://'+server.address+'/'
    print('MulimgViewer Web:',url,flush=True)
    if source is not None:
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
