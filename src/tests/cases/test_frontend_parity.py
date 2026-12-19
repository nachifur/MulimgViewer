"""Exercise the same workflows in the wx desktop and real Chromium frontends."""
from contextlib import contextmanager
import os
import json
from pathlib import Path
import shutil
import tempfile
import unittest
from unittest.mock import Mock, patch
from xml.etree import ElementTree

from PIL import Image
import test_configuration as desktop_cases
import wx

from mulimgviewer.browser import app
from mulimgviewer.browser.browser_controls import BrowserSession
from mulimgviewer.src.config_values import CONTROL_NAMES, SessionProfile, write_config
from mulimgviewer.src.languages import LANGUAGE_INFO
from mulimgviewer.src.localization import catalog
from mulimgviewer.src.source_drop import dropped_path_text, dropped_source
from mulimgviewer.src.viewer_backend import UnsupportedVideoFile
from mulimgviewer.src.viewer_session import NO_SUPPORTED_VIDEOS, ViewerSession
from support.chromium import eventually, open_browser

PACKAGE = Path(__file__).resolve().parents[3] / 'src' / 'mulimgviewer'
VIDEOS = Path(__file__).resolve().parents[1] / 'assets' / 'videos'


class SourceDropTests(unittest.TestCase):
    def test_invalid_video_uses_each_tab_language_and_preserves_the_path_once(self):
        template = UnsupportedVideoFile.template
        path = str((VIDEOS.parent / 'images' / 'source_001').resolve())
        options = dict(choice_input_mode=2, video_mode=True)
        with patch('mulimgviewer.src.localization.language', 'de'):
            first, second, desktop = BrowserSession(), BrowserSession(), ViewerSession()
            first.language = 'zh_CN'
            second.language = 'en'
            pending = []
            for session, code in ((first, 'zh_CN'), (second, 'en'), (desktop, 'de')):
                self.addCleanup(session.close)
                pending.append((session, code, session.submit_load([path], options)))
            for session, code, result in pending:
                with self.subTest(language=code):
                    with self.assertRaises(ValueError) as caught:
                        result.result(timeout=5)
                    expected = catalog(code).get(template, template).format(path=path)
                    self.assertEqual(str(caught.exception), expected)
                    self.assertTrue(session.has_status_error(caught.exception))
                    source, tip = session.status_fields(session._translate())[2]
                    self.assertIn(expected, source)
                    self.assertEqual(source.count(path), 1)
                    self.assertEqual(tip, source)
            first.language = 'es'
            self.assertIn(catalog('es')[template].format(path=path), first.status_fields()[2][0])
            self.assertIn(template.format(path=path), second.status_fields()[2][0])

    def test_video_roots_keep_drop_order_across_refresh_and_reject_partial_loads(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp).resolve()
            parent, second = root / 'first', root / 'second'
            nested = parent / 'nested'
            nested.mkdir(parents=True)
            second.mkdir()
            first_video = parent / '01.mp4'
            nested_video = nested / '02.mp4'
            added = second / '03.mp4'
            shutil.copyfile(VIDEOS / 'source_001.mp4', first_video)
            shutil.copyfile(VIDEOS / 'source_002.mp4', nested_video)
            self.assertEqual(dropped_source([parent], 2, True), (1, True, [parent]))
            mode, video, roots = dropped_source([nested, parent], 2, True)
            self.assertEqual((mode, video), (1, True))
            inputs = [str(path) for path in roots]
            options = dict(choice_input_mode=mode, video_mode=video, row_col='1,2')
            session = BrowserSession()
            try:
                session.submit_load(inputs, options).result(timeout=20)
                expected = [str(nested_video), str(first_video)]
                self.assertEqual(session.cfg.real_video_path, expected)
                self.assertEqual(session.sources, inputs)
                pipeline = session.video_pipeline
                with self.assertRaisesRegex(ValueError, 'No supported video files'):
                    session.submit_load([*inputs, str(second)], options).result(timeout=20)
                self.assertIs(session.video_pipeline, pipeline)
                self.assertEqual(session.sources, inputs)
                shutil.copyfile(VIDEOS / 'source_001.mp4', added)
                session.submit_load([*inputs, str(second)], options).result(timeout=20)
                self.assertEqual(session.cfg.real_video_path, [*expected, str(added)])
                extra = parent / '00.mp4'
                shutil.copyfile(VIDEOS / 'source_002.mp4', extra)
                session.submit_refresh({}).result(timeout=20)
                self.assertEqual(session.cfg.real_video_path,
                                 [str(nested_video), str(extra), str(first_video), str(added)])
            finally:
                session.close()

    def test_input_errors_have_translations_in_all_interface_languages(self):
        with self.assertRaises(ValueError) as invalid:
            dropped_path_text('https://example.invalid/movie.mp4', uri_list=True)
        for code in LANGUAGE_INFO:
            if code == 'en':
                continue
            messages = catalog(code)
            for key in (str(invalid.exception), NO_SUPPORTED_VIDEOS, 'A source selection is already loading',
                        UnsupportedVideoFile.template,
                        'A source selection or refresh is already loading'):
                with self.subTest(language=code, message=key):
                    self.assertTrue(messages[key].strip())


class FrontendParityTests(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.chromium = app._standalone_browser()
        if cls.chromium is None:
            raise unittest.SkipTest('Chromium, Chrome, or Edge is required')
        desktop_cases.ConfigurationTests.setUpClass()

    def setUp(self):
        # Cleanup is LIFO. Close desktop decoders before removing their inputs.
        temporary = tempfile.TemporaryDirectory()
        self.addCleanup(temporary.cleanup)
        self.desktop = desktop_cases.ConfigurationTests()
        self.desktop.setUp()
        self.addCleanup(self.desktop.doCleanups)
        self.addCleanup(self.desktop.tearDown)
        self.root = Path(temporary.name)
        self.web_configs = self.root / 'web-configs'
        for directory in (self.web_configs, self.desktop.directory):
            directory.mkdir()
            for name in ('config_schema.json', 'default_config.json', 'userdef_config.json'):
                shutil.copyfile(PACKAGE / 'configs' / name, directory / name)

    def native(self):
        directory = self.desktop.directory
        profile = SessionProfile.for_application(directory, user_directory=self.root / 'native-profile')
        # Both clients use copies of the checkout's config files and a
        # separate session. An outer test runner's profile override would
        # redirect only wx to an empty installed-app configuration.
        with patch.dict(os.environ, {'MULIMGVIEWER_PROFILE_DIR': ''}):
            return self.desktop.frame(session_profile=profile)

    @contextmanager
    def browser(self):
        session = BrowserSession(configuration_directory=self.web_configs,
                                 session_profile=SessionProfile.for_application(
                                     self.web_configs, user_directory=self.root / 'web-profile'))
        try:
            with patch.object(app.webbrowser, 'open'):
                server = app.start(session)
            try:
                with open_browser(self.chromium, self.root / 'chromium', 'http://' + server.address + '/') as browser:
                    ready = (
                        "typeof inputs !== 'undefined' && inputs.size > 0 && "
                        "document.getElementById('preferences_button')?.disabled === false"
                    )
                    try:
                        eventually(lambda: browser.evaluate(ready),
                                   'Viewer did not finish initializing', timeout=30)
                    except AssertionError as error:
                        state = browser.evaluate(
                            "({url: location.href, ready: document.readyState, "
                            "fields: typeof inputs === 'undefined' ? null : inputs.size, "
                            "message: document.getElementById('error')?.textContent || ''})"
                        )
                        raise AssertionError(f'{error}: {state}') from error
                    yield browser
            finally:
                server.shutdown()
                server.server_close()
        finally:
            session.close()

    def images(self, folder, count):
        source = self.root / folder
        source.mkdir()
        for index in range(count):
            Image.new('RGB', (24, 16), (50, index, 130)).save(source / f'{index:02}.png')
        return source

    @staticmethod
    def open_web(browser, source, count):
        browser.evaluate('command("open",' + json.dumps({
            'paths': [str(source)],
            'settings': {'choice_input_mode': 0, 'video_mode': False, 'row_col': '1,1'},
        }) + ')')
        eventually(lambda: browser.evaluate(f'revision>0 && Number(el("slider").max)==={count}'),
                   'The source did not appear in the browser')

    @staticmethod
    def open_index(browser):
        browser.evaluate('openIndex()')
        eventually(lambda: browser.evaluate('indexDialog.open && indexRows?.total>0'), 'Index did not open')

    @unittest.skipUnless(os.name == 'nt', 'Uses native Windows horizontal wheel messages')
    def test_horizontal_and_vertical_wheel_pan_with_matching_desktop_and_web_steps(self):
        import ctypes
        from ctypes import wintypes

        frame = self.native()
        frame.SetSize((1000, 640))
        frame.Layout()
        frame.display_bitmap(False, Image.new('RGBA', (2200, 1800), (0, 0, 0, 255)))
        frame.select_img_box.SetValue(True)
        viewport = frame.scrolledWindow_img
        point = viewport.ClientToScreen((12, 12))
        position = (point.x & 0xffff) | ((point.y & 0xffff) << 16)
        send = ctypes.windll.user32.SendMessageW
        send.argtypes = (wintypes.HWND, wintypes.UINT, wintypes.WPARAM, wintypes.LPARAM)
        send.restype = ctypes.c_ssize_t
        original = tuple(viewport.GetViewStart())
        with patch.object(frame.session, 'move_canvas_box') as move_box:
            for receiver, delta, direction in ((viewport, 120, 1), (frame, -120, -1)):
                before = tuple(viewport.GetViewStart())
                send(receiver.GetHandle(), 0x020E, (delta & 0xffff) << 16, position)
                after = tuple(viewport.GetViewStart())
                self.assertGreater(direction * (after[0] - before[0]), 0)
                self.assertEqual(after[1], original[1])
            move_box.assert_not_called()
        self.assertEqual(tuple(viewport.GetViewStart()), original)

        frame.select_img_box.SetValue(False)
        for accelerated, expected in ((False, 40), (True, 100)):
            frame.accelerated_canvas = accelerated
            for receiver in (viewport, frame):
                for delta, offset in ((-120, expected), (120, 0)):
                    send(receiver.GetHandle(), 0x020A, (delta & 0xffff) << 16, position)
                    self.assertEqual(tuple(viewport.CalcUnscrolledPosition((0, 0))), (0, offset))

        source = self.root / 'wide'
        source.mkdir()
        Image.new('RGB', (2200, 1800)).save(source / 'wide.png')
        with self.browser() as browser:
            self.open_web(browser, source, 1)
            self.assertTrue(browser.evaluate("""(()=>{
                el('select_img_box').checked=true;
                return stage.scrollWidth>stage.clientWidth;
            })()"""))
            step = browser.evaluate('viewportSteps.normal')
            # Scroll right over the image, then left over the viewport padding.
            for target, delta, direction in (('canvas', 120, 1), ('stage', -120, -1)):
                x, y = browser.evaluate(f"""(()=>{{
                    const r=el('{target}').getBoundingClientRect();
                    return [r.left+2,r.top+2];
                }})()""")
                before = browser.evaluate('stage.scrollLeft')
                browser.call('Input.dispatchMouseEvent', dict(
                    type='mouseWheel', x=x, y=y, deltaX=delta, deltaY=0))
                expected_left = before + direction * step
                eventually(lambda expected_left=expected_left: browser.evaluate('stage.scrollLeft') == expected_left,
                           'Horizontal wheel did not move the viewport')
            self.assertEqual(browser.evaluate('[stage.scrollLeft,stage.scrollTop]'), [0, 0])

            browser.evaluate("el('select_img_box').checked=false")
            for accelerated, expected in ((False, 40), (True, 100)):
                browser.evaluate('acceleratedCanvas=' + json.dumps(accelerated))
                for delta, offset in ((120, expected), (-120, 0)):
                    browser.call('Input.dispatchMouseEvent', dict(
                        type='mouseWheel', x=x, y=y, deltaX=0, deltaY=delta))
                    eventually(lambda offset=offset: browser.evaluate('stage.scrollTop') == offset,
                               'Vertical wheel did not move by the expected distance')
            self.assertEqual(browser.evaluate('stage.scrollLeft'), 0)

    def test_pending_decode_preserves_the_visible_image_and_revision(self):
        with self.browser() as browser:
            self.open_web(browser, self.images('pages', 2), 2)
            js = browser.evaluate
            js("""
                window.beforeDecode={src:img.src,revision,width:img.naturalWidth,alt:img.alt};
                const decode=HTMLImageElement.prototype.decode;
                HTMLImageElement.prototype.decode=async function(){
                    await new Promise(resolve=>window.resumeDecode=resolve);
                    return decode.call(this);
                };
                el('next').click();
            """)
            eventually(lambda: js("typeof window.resumeDecode==='function'"), 'Next page did not start decoding')
            self.assertTrue(js("img===el('canvas') && img.src===beforeDecode.src && "
                               "img.naturalWidth===beforeDecode.width && revision===beforeDecode.revision"))
            js("window.resumeDecode()")
            eventually(lambda: js('revision>beforeDecode.revision'), 'Decoded page did not appear')
            self.assertTrue(js("img===el('canvas') && img.src!==beforeDecode.src && "
                               "img.naturalWidth===beforeDecode.width && img.alt===beforeDecode.alt"))

    def test_late_decode_cannot_replace_the_canvas_after_a_new_seek(self):
        with self.browser() as browser:
            self.open_web(browser, self.images('delayed-seek', 3), 3)
            js = browser.evaluate
            js("""
                window.firstPage = {src: img.src, revision};
                window.waitingPolls = 0;
                const controls = presentPlaybackControls;
                presentPlaybackControls = function(state, version){
                    if(state.waiting && state.page===3 && state.presented_page===2)waitingPolls++;
                    controls(state, version);
                };
                const decode = HTMLImageElement.prototype.decode;
                HTMLImageElement.prototype.decode = async function(){
                    await new Promise(resolve=>window.releaseSeekDecode=resolve);
                    return decode.call(this);
                };
                void command('seek',{page:2});
            """)
            eventually(lambda: js('Boolean(window.releaseSeekDecode)'), 'Second page never started decoding')
            ready = BrowserSession.ready_frame
            with patch.object(BrowserSession, 'ready_frame',
                              lambda session, batch: None if batch == 2 else ready(session, batch)):
                js("command('seek',{page:3}).then(()=>true)")
                js('{const release=window.releaseSeekDecode; delete window.releaseSeekDecode; release()}')
                eventually(lambda: js('waitingPolls>=2 || Boolean(window.releaseSeekDecode)'),
                           'No state polling while the third page was pending')
                self.assertTrue(js('waitingPolls>=2 && !window.releaseSeekDecode && img.src===firstPage.src'),
                                'Repeated state poll fetched the abandoned second page')
            eventually(lambda: js('Boolean(window.releaseSeekDecode)'), 'Third page never started decoding')
            self.assertTrue(js('img.src===firstPage.src && revision===firstPage.revision'))
            js('window.releaseSeekDecode()')
            eventually(lambda: js('revision===firstPage.revision+2 && pageSlider.value==="3"'),
                       'Latest page did not replace the original')

    def test_automatic_pages_wait_for_paint_but_navigation_can_interrupt(self):
        with self.browser() as browser:
            self.open_web(browser, self.images('paint-opportunities', 6), 6)
            js = browser.evaluate
            js("""
                const mark = markCanvasPaint;
                markCanvasPaint = function(){
                    const raf = window.requestAnimationFrame;
                    window.requestAnimationFrame = fn => {window.drawNext = fn; return 0};
                    try{mark()}finally{window.requestAnimationFrame = raf}
                };
                void command('play', {interval:'0.01'});
            """)
            eventually(lambda: js("Boolean(canvasPaint?.resolve)"), 'The next page was not prepared')
            self.assertEqual(js('pageSlider.value'), '2')
            js('drawNext()')
            eventually(lambda: js("pageSlider.value==='3' && Boolean(canvasPaint?.resolve)"),
                       'The drawn page was not replaced')
            other = browser.call('Target.createTarget', {'url': 'about:blank'})['targetId']
            try:
                eventually(lambda: js("document.hidden && pageSlider.value==='4' && !canvasPaint"),
                           'Suspended animation callbacks blocked playback')
            finally:
                browser.call('Target.closeTarget', {'targetId': other})
            eventually(lambda: js("!document.hidden && Boolean(canvasPaint?.resolve)"),
                       'The restored canvas did not wait for a drawing opportunity')
            self.assertEqual(js('pageSlider.value'), '4')
            js('drawNext()')
            eventually(lambda: js("pageSlider.value==='5' && Boolean(canvasPaint?.resolve)"),
                       'Restoring the tab blocked further playback')
            js("command('pause').then(()=>command('seek',{page:1})).then(()=>true)")
            eventually(lambda: js("!playing && !publishingCanvas && pageSlider.value==='1' && !canvasPaint"),
                       'An interrupted paint blocked manual navigation')

    def test_playback_page_controls_follow_the_canvas_and_keep_a_manual_page_draft(self):
        with self.browser() as browser:
            self.open_web(browser, self.images('playback-page-controls', 4), 4)
            js = browser.evaluate
            js("""
                const decode=HTMLImageElement.prototype.decode;
                HTMLImageElement.prototype.decode=async function(){
                    await new Promise(resolve=>window.releasePageDecode=resolve);
                    return decode.call(this);
                };
                void command('play',{interval:'0.01'});
            """)

            def release_page_decode():
                js('{const release=window.releasePageDecode; delete window.releasePageDecode; release()}')

            eventually(lambda: js('Boolean(window.releasePageDecode)'), 'First playback frame did not start decoding')
            self.assertEqual(js('[pageSlider.value,el("page").value]'), ['1', '1'])
            release_page_decode()
            eventually(lambda: js('Boolean(window.releasePageDecode)'), 'Second playback frame did not start decoding')
            self.assertEqual(js('[pageSlider.value,el("page").value]'), ['2', '2'])
            js("""
                const field=el('page');
                field.focus();field.value='4';field.dispatchEvent(new Event('input'));
                command('pause');
            """)
            release_page_decode()
            eventually(lambda: js("!playing&&pageSlider.value==='3'"), 'Paused frame never reached the playback controls')
            self.assertTrue(js("document.activeElement===el('page')&&el('page').value==='4'"))
            js("""
                el('page').dispatchEvent(new KeyboardEvent('keydown',{key:'Enter'}));
            """)
            eventually(lambda: js("Boolean(window.releasePageDecode)&&pageSlider.value==='4'"),
                       'Explicit page jump did not update the controls before the frame decoded')
            release_page_decode()

    def test_queued_wheel_zoom_does_not_cross_a_source_change(self):
        with self.browser() as browser:
            self.open_web(browser, self.images('wheel-old-source', 2), 2)
            js = browser.evaluate
            js("""
                window.oldWheelSource=displayedInputRevision;
                window.wheelSources=[];
                const viewerFetch=fetch;
                fetch=async(path,options)=>{
                    const data=path==='/command'&&typeof options?.body==='string'&&JSON.parse(options.body);
                    if(data?.action!=='zoom-display')return viewerFetch(path,options);
                    window.wheelSources.push(data.input_revision);
                    const response=await viewerFetch(path,options);
                    if(window.wheelSources.length===1)
                        await new Promise(resolve=>window.releaseWheelReply=resolve);
                    return response;
                };
                window.wheelZoomIn=()=>stage.dispatchEvent(new WheelEvent('wheel',{deltaY:-100,ctrlKey:true}));
                el('zoomTool').click();window.wheelZoomIn();window.wheelZoomIn();
            """)
            eventually(lambda: js('Boolean(window.releaseWheelReply)'), 'First wheel zoom did not reach the server')
            self.open_web(browser, self.images('wheel-new-source', 3), 3)
            eventually(lambda: js('displayedInputRevision!==window.oldWheelSource'), 'New source did not reach the canvas')
            self.assertTrue(js("""
                (async()=>{
                    window.releaseWheelReply();await wheelZoom;
                    if(window.wheelSources.length!==1)return false;
                    window.wheelZoomIn();window.wheelZoomIn();await wheelZoom;
                    return window.wheelSources.length===3 &&
                        window.wheelSources.slice(1).every(source=>source===displayedInputRevision);
                })()
            """))

    def test_canvas_acceleration_menu_status_and_editable_shortcut(self):
        frame = self.native()
        frame._set_accelerator_focus(frame)

        def inspect_preferences(dialog):
            notebooks = (child for child in dialog.GetChildren() if isinstance(child, wx.Notebook))
            tabs = next(notebooks, None)
            self.assertIsNotNone(tabs, 'Preferences notebook was not created')
            self.assertTrue(any(isinstance(field, wx.TextCtrl) and field.GetValue() == 'SHIFT+S'
                                and field.IsEditable() for field in tabs.GetPage(0).GetChildren()))
            return wx.ID_CANCEL

        with patch.object(wx.Dialog, 'ShowModal', inspect_preferences):
            frame.show_preferences(None)
        frame.apply_hotkeys({'accelerate_canvas': 'ALT+J'})
        self.assertIn('Alt+J', frame.menu_accelerate_canvas.GetItemLabel())
        event = Mock()
        event.GetKeyCode.return_value = ord('J')
        event.GetModifiers.return_value = wx.MOD_ALT
        event.IsAutoRepeat.return_value = False
        frame._handle_viewer_key(event)
        self.assertTrue(frame.menu_accelerate_canvas.IsChecked())

        with self.browser() as browser:
            def key(letter, options):
                browser.evaluate(
                    "el('stage').focus();el('stage').dispatchEvent(new KeyboardEvent('keydown',"
                    + json.dumps(dict(key=letter, bubbles=True, **options)) + "))")

            self.assertEqual(browser.evaluate("el('menu_accelerate_canvas').querySelector('kbd').textContent"), 'Shift+S')
            checked = """getComputedStyle(el('menu_accelerate_canvas'),'::before').content.includes('✓')"""
            self.assertFalse(browser.evaluate(checked))
            key('S', {'shiftKey': True})
            self.assertEqual(browser.evaluate("el('menu_accelerate_canvas').getAttribute('aria-pressed')"), 'true')
            self.assertTrue(browser.evaluate(checked))
            self.assertIn('Fast scroll', browser.evaluate("el('mode').title"))
            browser.evaluate("el('menu_accelerate_canvas').click()")
            self.assertFalse(browser.evaluate(checked))
            self.assertNotIn('Fast scroll', browser.evaluate("el('mode').title"))
            browser.evaluate("el('preferences_button').click()")
            selector = "document.querySelector('#prefFields [data-key=accelerate_canvas]')"
            self.assertEqual(browser.evaluate(selector + '.value'), 'SHIFT+S')
            browser.evaluate(selector + ".value='ALT+J';el('prefOK').click();void 0")
            eventually(lambda: browser.evaluate("!el('preferences').open"), 'Preferences did not save')
            self.assertEqual(browser.evaluate("el('menu_accelerate_canvas').querySelector('kbd').textContent"), 'Alt+J')
            key('S', {'shiftKey': True})
            self.assertEqual(browser.evaluate("el('menu_accelerate_canvas').getAttribute('aria-pressed')"), 'false')
            key('J', {'altKey': True})
            self.assertEqual(browser.evaluate("el('menu_accelerate_canvas').getAttribute('aria-pressed')"), 'true')
            self.assertIn('Fast scroll', browser.evaluate("el('mode').title"))

    def test_file_drop_routes_the_same_local_sources_and_keeps_unavailable_paths_safe(self):
        first = self.images('first folder', 2)
        second = self.images('second folder', 2)
        frame = self.native()
        frame.video_mode.SetValue(False)
        frame.row_col.ChangeValue('1,2')
        target = frame.scrolledWindow_img.GetDropTarget()
        self.assertTrue(target.OnDropFiles(0, 0, [str(second), str(first)]))

        def desktop_sources():
            wx.YieldIfNeeded()
            return list(frame.session.sources) == [str(second), str(first)]

        eventually(desktop_sources, 'Desktop dropped sources did not load in drop order')
        self.assertEqual(frame.choice_input_mode.GetSelection(), 2)
        with self.browser() as browser:
            browser.evaluate("""el('video_mode').checked=false;el('row_col').value='1,2';
            window.dropOnStage=(mime,text,target=el('stage'))=>{
                const dataTransfer=new DataTransfer();
                if(mime)dataTransfer.setData(mime,text);
                else dataTransfer.items.add(new File(['image'], '01.png', {type:'image/png'}));
                return !target.dispatchEvent(new DragEvent('drop',{dataTransfer,bubbles:true,cancelable:true}));
            };void 0""")
            paths = '# Paths copied from a local file manager\r\n' + second.as_uri() + '\r\n' + first.as_uri()
            self.assertTrue(browser.evaluate('dropOnStage("text/uri-list",' + json.dumps(paths) + ')'))
            eventually(lambda: browser.evaluate('revision>0 && el("inputMode").selectedIndex===2'),
                       'Browser did not open the dropped URIs')
            self.assertEqual(browser.evaluate("command('manual-sources',{video:false}).then(result=>result.paths)"),
                             list(frame.session.sources))

            previous_revision = browser.evaluate('revision')
            browser.evaluate("el('row_col').value='1,1';showAbout();void 0")
            self.assertTrue(browser.evaluate('dropOnStage("text/plain",' +
                                             json.dumps(str(first / '01.png')) + ')'))
            eventually(lambda: browser.evaluate(f'revision>{previous_revision} && '
                                                'el("inputMode").selectedIndex===0 && pageCount===2'),
                       'Browser did not open the containing folder of the dropped image')
            self.assertTrue(browser.evaluate("el('about').open"))
            self.assertEqual(browser.evaluate("el('aboutDetails').querySelector('a').href"),
                             'mailto:nachifur@qq.com')
            self.assertEqual(browser.evaluate("el('aboutDetails').querySelector('a').textContent"),
                             'nachifur@qq.com')
            before = browser.evaluate('revision')
            self.assertTrue(browser.evaluate("dropOnStage(null,null,el('about'))"))
            self.assertFalse(browser.evaluate("Boolean(el('error').textContent)"))
            browser.evaluate("el('about').close();el('about').showModal();void 0")
            self.assertTrue(browser.evaluate("dropOnStage(null)"))
            self.assertFalse(browser.evaluate("Boolean(el('error').textContent)"))
            browser.evaluate("el('about').close()")
            self.assertTrue(browser.evaluate('dropOnStage(null)'))
            self.assertEqual(browser.evaluate('revision'), before)
            self.assertTrue(browser.evaluate("el('error').title===uiText("
                                             "'Use Open to select local files, or drop their full paths.')"))

    def test_dropping_video_folders_from_manual_mode_switches_both_clients_to_auto(self):
        first, second = self.root / 'first', self.root / 'second'
        first.mkdir()
        second.mkdir()
        shutil.copyfile(VIDEOS / 'source_001.mp4', first / '01.mp4')
        shutil.copyfile(VIDEOS / 'source_002.mp4', second / '02.mp4')
        frame = self.native()
        frame.video_mode.SetValue(True)
        frame.choice_input_mode.SetSelection(2)
        frame.row_col.ChangeValue('1,2')
        paths = [str(second), str(first)]
        self.assertTrue(frame.scrolledWindow_img.GetDropTarget().OnDropFiles(0, 0, paths))

        def native_ready():
            wx.YieldIfNeeded()
            return frame.session.presented_batch == 0

        eventually(native_ready, 'Desktop did not present both dropped video folders', timeout=20)
        self.assertEqual(frame.choice_input_mode.GetSelection(), 1)
        self.assertEqual(frame.session.sources, paths)
        self.assertEqual(frame.session.cfg.real_video_path, [str(second / '02.mp4'), str(first / '01.mp4')])
        with self.browser() as browser:
            browser.evaluate("""
                el('video_mode').checked=true;
                el('inputMode').selectedIndex=2;
                el('row_col').value='1,2';
                const transfer=new DataTransfer();
                transfer.setData('text/uri-list',""" + json.dumps(second.as_uri() + '\r\n' + first.as_uri()) + """);
                stage.dispatchEvent(new DragEvent('drop',{dataTransfer:transfer,bubbles:true,cancelable:true}));
            """)
            eventually(lambda: browser.evaluate("revision>0 && el('inputMode').selectedIndex===1 && "
                                                "el('video_mode').checked && pageCount===8"),
                       'Browser did not present both dropped video folders', timeout=20)

    def test_fullscreen_shortcut_and_escape_priorities(self):
        frame = self.native()
        frame.Show()
        frame.ProcessWindowEvent(wx.CommandEvent(wx.EVT_MENU.typeId, frame.menu_fullscreen.GetId()))
        self.assertTrue(frame.IsFullScreen())
        self.assertTrue(frame.menu_fullscreen.IsChecked())
        escape = Mock()
        escape.GetModifiers.return_value = wx.MOD_NONE
        escape.GetKeyCode.return_value = wx.WXK_ESCAPE
        escape.ControlDown.return_value = escape.CmdDown.return_value = False
        escape.AltDown.return_value = escape.ShiftDown.return_value = False
        frame.start_flag = 1
        frame._handle_viewer_key(escape)
        self.assertEqual(frame.start_flag, 0)
        self.assertTrue(frame.IsFullScreen())
        frame._handle_viewer_key(escape)
        self.assertFalse(frame.IsFullScreen())
        self.assertFalse(frame.menu_fullscreen.IsChecked())

        with self.browser() as browser:
            self.open_web(browser, self.images('fullscreen', 2), 2)
            key = {'key': 'F11', 'code': 'F11', 'windowsVirtualKeyCode': 122}
            browser.call('Input.dispatchKeyEvent', {**key, 'type': 'keyDown'})
            browser.call('Input.dispatchKeyEvent', {**key, 'type': 'keyUp'})
            eventually(lambda: browser.evaluate('Boolean(document.fullscreenElement)'),
                       'F11 did not enter browser fullscreen')
            self.assertTrue(browser.evaluate("""fitViewer({fit:true,fit_ticket:'refresh',revision});
                lastFitTicket==='refresh'&&!document.body.classList.contains('fit-window')"""))
            browser.evaluate("""window.sendEscape=()=>el('stage').dispatchEvent(new KeyboardEvent('keydown',
                {key:'Escape',bubbles:true,cancelable:true}));
                drag={};sendEscape();void 0""")
            self.assertTrue(browser.evaluate('drag===null && Boolean(document.fullscreenElement)'))
            browser.evaluate('sendEscape()')
            eventually(lambda: browser.evaluate("!document.fullscreenElement && el('menu_fullscreen').getAttribute('aria-pressed')==='false'"),
                       'Escape did not exit browser fullscreen')

    def test_settings_menu_and_language_entry_points(self):
        layout = json.loads((PACKAGE / 'browser/ui/layouts/main_gui.json').read_text(encoding='utf-8'))
        frame = self.native()
        with self.browser() as browser:
            def leaves(node):
                if node['children']:
                    for child in node['children']:
                        yield from leaves(child)
                elif node['kind'] in ('checkbox', 'choice', 'text', 'slider', 'colour', 'button'):
                    yield node['name']

            fields = [name for pane in layout['panes'] for name in leaves(pane['content'])]
            aliases = {name: widget for widget, name in CONTROL_NAMES.items()}
            tree = ElementTree.parse(PACKAGE / 'desktop/ui/layouts/main_gui.fbp')
            menus = [node.findtext("property[@name='name']")
                     for node in tree.findall(".//object[@class='wxMenuItem']")]
            for name in fields:
                self.assertTrue(hasattr(frame, aliases.get(name, name)), name)
            for name in menus:
                self.assertIsInstance(getattr(frame, name), wx.MenuItem, name)
            self.assertEqual(browser.evaluate(json.dumps(fields + menus) + '.filter(name=>!el(name))'), [])
            self.assertEqual(browser.evaluate("Array.from(el('languageChoices').querySelectorAll('input'),node=>node.value)"),
                             list(LANGUAGE_INFO))

    def test_deferred_video_frame_writes_are_opt_in_and_round_trip_in_both_clients(self):
        frame = self.native()
        field = frame.video_defer_original_frames
        self.assertFalse(field.GetValue())
        self.assertFalse(frame.session.cfg.video_defer_original_frames)
        self.assertIn('Other programs see those files', field.GetToolTipText())
        source = self.images('deferred-frame-setting', 1)
        frame.video_mode.SetValue(False)
        frame._open_input([str(source)], 0, video=False)
        encoding = frame.cache_save_format.GetSelection()
        field.SetValue(True)
        self.assertFalse(frame.session.cfg.video_defer_original_frames)
        frame.refresh(None)
        self.assertTrue(frame.session.cfg.video_defer_original_frames)
        self.assertEqual(frame.cache_save_format.GetSelection(), encoding)
        frame.save_configuration(None)
        field.SetValue(False)
        frame.load_configuration(None)
        self.assertTrue(field.GetValue())

        with self.browser() as browser:
            self.assertFalse(browser.evaluate("el('video_defer_original_frames').checked"))
            self.assertIn('Other programs see those files',
                          browser.evaluate("el('video_defer_original_frames').title"))
            encoding = browser.evaluate("el('cache_save_format').value")
            browser.evaluate("el('video_defer_original_frames').click();void 0")
            browser.evaluate("configActions.save_config_button()")
            saved = json.loads((self.web_configs / 'userdef_config.json').read_text(encoding='utf-8'))
            self.assertTrue(saved['output']['video_defer_original_frames'])
            browser.evaluate("loadConfig('reset')")
            self.assertFalse(browser.evaluate("el('video_defer_original_frames').checked"))
            browser.evaluate("loadConfig('load')")
            self.assertTrue(browser.evaluate("el('video_defer_original_frames').checked"))
            self.assertEqual(browser.evaluate("el('cache_save_format').value"), encoding)

    def test_startup_and_reset_use_the_same_settings_and_font(self):
        frame = self.native()
        with self.browser() as browser:
            def settings_agree():
                self.assertEqual(browser.evaluate('values()'), frame._settings_values())
                self.assertEqual(browser.evaluate("el('title_font').selectedOptions[0].text"),
                                 frame.title_font.GetStringSelection())

            settings_agree()
            frame.reset_configuration(None)
            browser.evaluate("loadConfig('reset')")
            settings_agree()

    def test_startup_recovers_when_initial_reads_temporarily_fail(self):
        # A short outage must not leave an empty form or require a page reload.
        from contextlib import ExitStack

        methods = ('fields', 'form_layout', 'translations', 'preferences')
        attempts = dict.fromkeys(methods, 0)

        def interrupt_first(name, original, is_static=False):
            def wrapped(*args, **kwargs):
                attempts[name] += 1
                if attempts[name] == 1:
                    raise RuntimeError('Temporary startup read failure')
                return original(*args, **kwargs)
            return staticmethod(wrapped) if is_static else wrapped

        with ExitStack() as patches:
            for name in methods:
                patches.enter_context(patch.object(BrowserSession, name, interrupt_first(
                    name, getattr(BrowserSession, name), name == 'form_layout')))
            with self.browser() as browser:
                self.assertTrue(browser.evaluate("!el('open').disabled && !!viewportSteps && !!prefs.hotkeys"))
                self.assertEqual(browser.evaluate("el('languageChoices').querySelectorAll('input').length"),
                                 len(LANGUAGE_INFO))
                self.assertTrue(all(count >= 2 for count in attempts.values()), attempts)
                self.assertEqual(browser.evaluate("Array.from(document.querySelectorAll('[id]'),x=>x.id).filter((id,i,a)=>a.indexOf(id)!==i)"), [])
                self.open_web(browser, self.images('startup-recovery', 2), 2)

    def test_browser_only_legacy_font_keeps_its_file_in_the_shared_profile(self):
        from mulimgviewer.src.render_layout import legacy_browser_title_fonts, title_font_catalog

        user = self.root / 'legacy-browser'
        user.mkdir()
        legacy = legacy_browser_title_fonts()
        write_config(user / 'web-session.json', {'output': {'title_font': 6}})
        empty_seed = self.root / 'empty-seed'
        profile = SessionProfile.for_application(empty_seed, user_directory=user)
        fonts = title_font_catalog()
        selected = profile.read()['title_font_name']
        self.assertEqual(Path(dict(fonts)[selected]), legacy[6])

    def test_legacy_configuration_roles_migrate_in_either_client(self):
        for directory in (self.web_configs, self.desktop.directory):
            (directory / 'config_schema.json').unlink()
            write_config(directory / 'default_config.json', {'output': {'show_scale': '0.33,0.33'}})
            write_config(directory / 'userdef_config.json', {'output': {'show_scale': '1,1'}})
        frame = self.native()
        with self.browser() as browser:
            for action, expected in (('reset', '1,1'), ('load', '0.33,0.33')):
                frame.load_configuration(None, config_name={'reset': 'default_config.json',
                                                            'load': 'userdef_config.json'}[action])
                browser.evaluate(f'loadConfig({json.dumps(action)})')
                self.assertEqual(browser.evaluate("el('show_scale').value"), expected)
                self.assertEqual(frame.show_scale.GetValue(), expected)

    def test_large_title_accepts_save_configuration_and_refresh(self):
        frame = self.native()
        source = self.images('title-source', 1)
        title = '\u56fe' * 2900000
        frame._open_input([str(source)], 0, video=False)
        frame.rename_edit_txt.ChangeValue(title)
        frame.save_configuration(None)
        saved = json.loads((self.desktop.directory / 'userdef_config.json').read_text(encoding='utf-8'))
        self.assertEqual(saved['output']['title_rename_text'], title)
        frame.refresh(None)
        self.assertEqual(frame.session.configuration_values()['title_rename_text'], title)
        with self.browser() as browser:
            self.open_web(browser, source, 1)
            browser.evaluate("""window.parityReplies={};
                const viewerFetch=fetch;
                fetch=(url, options)=>viewerFetch(url,options).then(response=>{
                    if(['/configuration','/command'].includes(url)&&typeof options?.body==='string'){
                        const action=JSON.parse(options.body).action;
                        if(['save','refresh'].includes(action))parityReplies[action]=response.status;
                    }
                    return response;
                });
                el('title_rename_text').value=String.fromCodePoint(0x56fe).repeat(2900000);
                el('save_config_button').click()""")
            saved_status = eventually(lambda: browser.evaluate('parityReplies.save'), 'Settings save did not return')
            self.assertEqual(saved_status, 200)
            eventually(lambda: browser.evaluate('!applyingConfiguration'), 'Save controls did not unlock')
            browser.evaluate("el('apply').click()")
            self.assertEqual(eventually(lambda: browser.evaluate('parityReplies.refresh'), 'Refresh did not return'), 200)
            saved = json.loads((self.web_configs / 'userdef_config.json').read_text(encoding='utf-8'))
            self.assertEqual(saved['output']['title_rename_text'], title)

    def test_long_title_injection_writes_the_same_png_metadata(self):
        import piexif
        import piexif.helper

        frame = self.native()
        native_source = self.images('native-title', 1)
        web_source = self.images('web-title', 1)
        title = '\u56fe' * 22500
        self.assertTrue(frame._open_input([str(native_source)], 0, video=False))

        def native_ready():
            wx.YieldIfNeeded()
            return frame.session.current_page_displayed()

        eventually(native_ready, 'Desktop image did not finish painting')
        target = (frame.session.revision, 0)
        self.assertTrue(frame.inject_new_title(title, target=target), frame.session.action_notice)
        with self.browser() as browser:
            self.open_web(browser, web_source, 1)
            browser.evaluate("""el('title_rename_text').value=String.fromCodePoint(0x56fe).repeat(22500);
                const surfaceBounds=surface.getBoundingClientRect();
                void openCanvasMenu(surfaceBounds.left+2,surfaceBounds.top+2)""")
            eventually(lambda: browser.evaluate("imageMenu.open && !el('inject').hidden"), 'Title menu did not open')
            browser.evaluate("el('inject').click()")
            browser.evaluate('controlCommands.then(()=>true)')

        def read_title(path):
            with Image.open(path) as image:
                exif = piexif.load(image.info['exif'])
                return piexif.helper.UserComment.load(exif['Exif'][piexif.ExifIFD.UserComment])

        self.assertEqual(read_title(native_source / '00.png'), title)
        self.assertEqual(read_title(web_source / '00.png'), title)

    def test_save_shortcuts_track_paused_exports_and_invalid_bindings_keep_the_editor_open(self):
        with self.browser() as browser:
            browser.evaluate("applyPreferences({hotkeys:{save_img:'F6',pause_tasks:'F7'}})")
            self.assertIn('F6', browser.evaluate("el('save').title"))
            self.assertIn('F7', browser.evaluate("el('auto_save_all').title"))
            browser.evaluate("""displayExportStatus({sequence:exportSequence+1,can_press:true,
                                 resumable:true,text:'Paused'});void 0""")
            self.assertEqual(browser.evaluate("el('save').title"), 'Continue saving (F6).')
            browser.evaluate("""el('preferences_button').click();
                document.querySelector('#prefFields [data-key=save_img]').value='F7';
                el('prefOK').click();void 0""")
            eventually(lambda: browser.evaluate("document.querySelectorAll('dialog:modal').length===2"),
                       'Rejected shortcut did not produce an error in the editor')
            self.assertTrue(browser.evaluate("el('preferences').open"))
            self.assertEqual(browser.evaluate("prefs.hotkeys.save_img"), 'F6')
            self.assertEqual(browser.evaluate("document.querySelector('#prefFields [data-key=save_img]').value"), 'F7')

    def test_preferences_persist_the_current_settings_draft(self):
        frame = self.native()
        frame.show_scale.ChangeValue('0.77,0.77')
        with patch.object(wx.Dialog, 'ShowModal', return_value=wx.ID_OK):
            frame.show_preferences(None)
        saved_native = self.root / 'native-profile' / 'session_config.json'
        expected = json.loads(saved_native.read_text(encoding='utf-8'))['output']['show_scale']

        with self.browser() as browser:
            browser.evaluate("""const sendViewerRequest=request;
                window.failDraftOnce=true;
                window.preferenceWrites=0;
                request=(path,data)=>{
                    if(path==='/configuration'&&data.action==='draft'&&window.failDraftOnce){
                        window.failDraftOnce=false;
                        return Promise.reject(new Error('Temporary draft failure'));
                    }
                    if(path==='/preferences'&&data.hotkeys)++window.preferenceWrites;
                    return sendViewerRequest(path,data);
                };
                draftDelay=20000;
                const field=el('show_scale');
                field.value='0.77,0.77';
                field.dispatchEvent(new Event('input',{bubbles:true}));
                el('preferences_button').click();
                el('prefOK').click();void 0""")
            eventually(lambda: browser.evaluate("el('viewerMessage').open"),
                       'Failed draft did not block the preference submission')
            self.assertEqual(browser.evaluate('window.preferenceWrites'), 0)
            browser.evaluate("el('viewerMessageDismiss').click()")
            eventually(lambda: browser.evaluate("!el('prefOK').disabled"), 'Preferences did not allow retry')
            browser.evaluate("el('prefOK').click()")
            eventually(lambda: browser.evaluate("!el('preferences').open"), 'Preferences did not apply')
            self.assertEqual(browser.evaluate('window.preferenceWrites'), 1)
            saved_web = self.root / 'web-profile' / 'session_config.json'
            actual = json.loads(saved_web.read_text(encoding='utf-8'))['output']['show_scale']
            self.assertEqual(actual, expected)
            self.assertEqual(actual, '0.77,0.77')

    def test_language_switch_requires_the_current_settings_draft(self):
        with self.browser() as browser:
            browser.evaluate("""window.previousLanguage=currentLanguage;
                window.newLanguage=currentLanguage==='ja'?'es':'ja';
                window.languageWritesSent=0;
                window.blockDraft=true;
                const sendViewerRequest=request;
                request=(path,data)=>{
                    if(path==='/configuration'&&data.action==='draft'&&window.blockDraft){
                        window.blockDraft=false;
                        return Promise.reject(new Error('Draft temporarily unavailable'));
                    }
                    if(path==='/language'&&data.code)++window.languageWritesSent;
                    return sendViewerRequest(path,data);
                };
                draftDelay=20000;
                const field=el('show_scale');
                field.value='0.77,0.77';
                field.dispatchEvent(new Event('input',{bubbles:true}));
                el('languageChoices').querySelector('input[value="'+window.newLanguage+'"]').click();
                void 0""")
            eventually(lambda: browser.evaluate(
                '!window.blockDraft&&el("languageChoices").querySelector(":checked")?.value===window.previousLanguage'),
                'Language radio button did not roll back after the failed draft')
            self.assertEqual(browser.evaluate('currentLanguage'), browser.evaluate('window.previousLanguage'))
            self.assertEqual(browser.evaluate('window.languageWritesSent'), 0)

            browser.evaluate("""el('languageChoices').querySelector('input[value="'+window.newLanguage+'"]').click();
                void 0""")
            eventually(lambda: browser.evaluate('currentLanguage===window.newLanguage'),
                       'Retrying did not apply the requested language')
            self.assertEqual(browser.evaluate('window.languageWritesSent'), 1)
            saved = self.root / 'web-profile' / 'session_config.json'
            document = json.loads(saved.read_text(encoding='utf-8'))
            self.assertEqual(document['language'], browser.evaluate('window.newLanguage'))
            self.assertEqual(document['output']['show_scale'], '0.77,0.77')

    def test_language_recovers_a_lost_write_reply_without_resubmitting(self):
        with self.browser() as browser:
            result = browser.evaluate("""(async()=>{
                const send=fetch;let writes=0;
                window.fetch=async(url,options)=>{
                    if(url==='/language'&&JSON.parse(options.body).code){
                        ++writes;
                        const response=await send(url,options);await response.text();
                        throw new TypeError('Language reply lost after commit');
                    }
                    return send(url,options);
                };
                let error=null;try{await language('ja')}catch(e){error=e.message}
                const backend=await request('/language',{});
                return {error,writes,backend:backend.code,current:currentLanguage,
                    checked:el('languageChoices').querySelector(':checked').value};
            })()""")
            self.assertIsNone(result['error'])
            self.assertEqual(result['writes'], 1)
            self.assertEqual([result['backend'], result['current'], result['checked']], ['ja'] * 3)

    def test_preferences_recovers_a_lost_write_reply_without_resubmitting(self):
        with self.browser() as browser:
            browser.evaluate("""const send=fetch;window.preferenceCommits=0;window.preferenceChecks=0;
                window.fetch=async(url,options)=>{
                    if(url==='/preferences'&&JSON.parse(options.body).verify&&++window.preferenceChecks===1)
                        return new Response('Read temporarily unavailable',{status:503});
                    if(url==='/preferences'&&JSON.parse(options.body).hotkeys){
                        ++window.preferenceCommits;
                        const response=await send(url,options);await response.text();
                        throw new TypeError('Preferences reply lost after commit');
                    }
                    return send(url,options);
                };
                el('preferences_button').click();
                el('prefFields').querySelector('[data-key="next_img"]').value='CTRL+J';
                const exif=el('prefFields').querySelector('[data-section="exif_display"]');
                exif.checked=!exif.checked;
                el('prefOK').click();void 0""")
            eventually(lambda: browser.evaluate("!el('preferences').open||el('viewerMessage').open"),
                       'Preferences did not finish reconciling the saved values')
            self.assertFalse(browser.evaluate("el('viewerMessage').open"))
            self.assertEqual(browser.evaluate('window.preferenceCommits'), 1)
            self.assertGreaterEqual(browser.evaluate('window.preferenceChecks'), 2)
            actual = browser.evaluate("request('/preferences',{})")
            self.assertEqual(browser.evaluate('prefs.hotkeys'), actual['hotkeys'])
            self.assertEqual(browser.evaluate('prefs.exif_display'), actual['exif_display'])
            self.assertEqual(actual['hotkeys']['next_img'], 'CTRL+J')

    def test_undelivered_settings_writes_are_not_reported_as_successful(self):
        with self.browser() as browser:
            result = browser.evaluate("""(async()=>{
                const before={language:currentLanguage,hotkeys:prefs.hotkeys,settings:values()};
                const send=fetch;let writes=0;
                window.fetch=async(url,options)=>{
                    const data=options?.body?JSON.parse(options.body):{};
                    if((url==='/language'&&data.code)||(url==='/preferences'&&data.hotkeys)||
                        (url==='/configuration'&&data.action==='reset')){
                        ++writes;throw new TypeError('Request never reached the backend');
                    }
                    return send(url,options);
                };
                const errors=[];
                for(const operation of [()=>language(currentLanguage==='ja'?'es':'ja'),
                    ()=>applyPreferences({hotkeys:{next_img:'CTRL+J'}}),()=>loadConfig('reset')]){
                    try{await operation()}catch(error){errors.push(error.message)}
                }
                return {errors,writes,before,after:{language:currentLanguage,hotkeys:prefs.hotkeys,settings:values()},
                    locked:applyingConfiguration||document.querySelector('main').inert};
            })()""")
            self.assertEqual(result['writes'], 3)
            self.assertEqual(len(result['errors']), 3)
            self.assertEqual(result['after'], result['before'])
            self.assertFalse(result['locked'])

    def test_temporary_frame_transfer_failure_retries_the_same_page(self):
        source = self.images('frame-retry', 2)
        with self.browser() as browser:
            self.open_web(browser, source, 2)
            browser.evaluate("""window.previousCanvas=revision;
                window.canvasFailureCommands=0;
                const fetchViewer=fetch;
                fetch=(path,options)=>{
                    if(path==='/command'&&typeof options?.body==='string'&&
                        JSON.parse(options.body).action==='display-failed')++window.canvasFailureCommands;
                    if(typeof path==='string'&&path.startsWith('/frame/')){
                        if(!window.retryFramePath){
                            window.retryFramePath=path;
                            return Promise.resolve(new Response('',{status:503}));
                        }
                        if(path===window.retryFramePath&&!window.releaseFrame){
                            return new Promise(resolve=>window.releaseFrame=()=>resolve(fetchViewer(path,options)));
                        }
                    }
                    return fetchViewer(path,options);
                };
                el('next').click();void 0""")
            eventually(lambda: browser.evaluate('Boolean(window.releaseFrame)'), 'Same frame was never retried')
            self.assertTrue(browser.evaluate('revision===window.previousCanvas'))
            self.assertEqual(browser.evaluate('window.canvasFailureCommands'), 0)
            browser.evaluate('window.releaseFrame();void 0')
            eventually(lambda: browser.evaluate('revision>window.previousCanvas'), 'Recovered frame never appeared')
            self.assertEqual(browser.evaluate('window.canvasFailureCommands'), 0)

    def test_canvas_tiles_reappear_after_scroll_without_a_second_scroll(self):
        source = self.root / 'tile-retry'
        source.mkdir()
        Image.new('RGB', (4000, 1000), (50, 15, 130)).save(source / 'canvas.png')
        with patch('mulimgviewer.src.viewer_session.tiled_display', return_value=True), self.browser() as browser:
            browser.evaluate("command('open',"+json.dumps({
                'paths': [str(source)],
                'settings': {'choice_input_mode': 0, 'video_mode': False, 'show_scale': '1,1',
                             'row_col': '1,1', 'title_show': False, 'auto_layout_check': False},
            })+')')
            eventually(lambda: browser.evaluate('tileScene?.tiles.size>0 && stage.scrollWidth>stage.clientWidth+1100'),
                       'Tiled image did not exceed the viewport')
            browser.evaluate("""const fetchViewer=fetch;
                window.previousTileCount=tileScene.tiles.size;
                fetch=(path,options)=>{
                    if(typeof path==='string'&&path.startsWith('/tile/')){
                        if(!window.failedTilePath){
                            window.failedTilePath=path;
                            return Promise.reject(new TypeError('Temporary tile transport error'));
                        }
                        if(path===window.failedTilePath&&!window.releaseTile){
                            return new Promise(resolve=>window.releaseTile=()=>resolve(fetchViewer(path,options)));
                        }
                    }
                    return fetchViewer(path,options);
                };
                stage.scrollLeft=1100;void 0""")
            eventually(lambda: browser.evaluate('Boolean(window.releaseTile)'), 'Scrolled tile was never retried')
            self.assertEqual(browser.evaluate('tileScene.tiles.size'), browser.evaluate('window.previousTileCount'))
            browser.evaluate('window.releaseTile();void 0')
            eventually(lambda: browser.evaluate("tileScene.tiles.has(window.failedTilePath.split('/').slice(-2).join(','))"),
                       'Recovered tile did not appear at the original scroll position')
            self.assertEqual(browser.evaluate('stage.scrollLeft'), 1100)

    def test_export_directory_closes_when_only_progress_read_fails(self):
        source = self.images('export-feedback', 1)
        destination = self.root / 'exports'
        destination.mkdir()
        with self.browser() as browser:
            self.open_web(browser, source, 1)
            browser.evaluate("""el('output_directory').value='';
                el('save_format').value='1';el('choice_output').value='0';
                el('save').click();void 0""")
            eventually(lambda: browser.evaluate("el('picker').open&&pickerPurpose==='export'"),
                       'Save did not ask for an output directory')
            browser.evaluate("browse(" + json.dumps(str(destination)) + ")")
            browser.evaluate("""const viewerFetch=fetch;
                window.failedProgressReads=0;
                window.exportSubmissions=0;
                fetch=(path,options)=>{
                    if(path==='/command'&&JSON.parse(options.body).action==='export-directory')
                        ++window.exportSubmissions;
                    if(path==='/export-state'&&!options?.signal){
                        ++window.failedProgressReads;
                        return Promise.reject(new TypeError('Temporary progress transport error'));
                    }
                    return viewerFetch(path,options);
                };
                el('useDir').click();void 0""")
            eventually(lambda: list(destination.rglob('*.png')), 'Save did not produce an image')
            eventually(lambda: browser.evaluate("!el('picker').open"),
                       'Completed save left the output directory dialog open')
            self.assertGreater(browser.evaluate('window.failedProgressReads'), 0)
            self.assertEqual(browser.evaluate('window.exportSubmissions'), 1)
            self.assertIsNone(browser.evaluate('pendingExport'))
            self.assertEqual(Path(browser.evaluate("el('output_directory').value")), destination)
            eventually(lambda: browser.evaluate("el('saveProgress').title===uiText('Save: success')"),
                       'The successful save was not shown in the status bar')

    @staticmethod
    def drop_command_replies(browser, actions):
        browser.evaluate("""window.lostReplies={};const send=fetch;
            window.fetch=async(path,options)=>{
                const action=options?.headers?.['X-Viewer-Action'];
                if(""" + json.dumps(actions) + """.includes(action)&&['/command','/open-sources'].includes(path)){
                    window.lostReplies[action]=(window.lostReplies[action]||0)+1;
                    const response=await send(path,options);await response.text();
                    throw new TypeError('Command reply lost after execution');
                }
                return send(path,options);
            };void 0""")

    def test_source_editor_closes_and_navigation_advances_once_after_lost_replies(self):
        source = self.images('source-reply', 3)
        with self.browser() as browser:
            self.drop_command_replies(browser, ['open', 'next'])
            browser.evaluate("el('video_mode').checked=false;el('row_col').value='1,1';openSources(2)")
            browser.evaluate("el('paths').value=" + json.dumps(str(source)) +
                             ";el('paths').dispatchEvent(new Event('input',{bubbles:true}));el('load').click();void 0")
            eventually(lambda: browser.evaluate("!el('sources').open||el('sourceError').textContent.length>0"),
                       'Source selection did not finish')
            self.assertFalse(browser.evaluate("el('sources').open"))
            eventually(lambda: browser.evaluate('revision>0&&Number(el("slider").max)===3'), 'Source not displayed')
            browser.evaluate("el('next').click();void 0")
            eventually(lambda: browser.evaluate('Number(el("page").value)===2'), 'Next did not reach page 2')
            self.assertEqual(browser.evaluate('window.lostReplies'), {'open': 1, 'next': 1})

    def test_interval_keeps_the_committed_value_after_a_lost_reply(self):
        with self.browser() as browser:
            self.drop_command_replies(browser, ['interval'])
            result = browser.evaluate("""(async()=>{
                const field=el('interval');field.value='0.12';field.dispatchEvent(new Event('input',{bubbles:true}));
                let error=null;try{await submitInterval('interval')}catch(e){error=e.message}
                return {error,manual:manualInterval,applied:appliedManualInterval,edited:intervalEdited};
            })()""")
            self.assertIsNone(result['error'])
            self.assertEqual(result['manual'], '0.12')
            self.assertEqual(result['applied'], '0.12')
            self.assertFalse(result['edited'])
            self.assertEqual(browser.evaluate('window.lostReplies'), {'interval': 1})

    def test_save_finishes_once_when_both_command_replies_are_lost(self):
        destination = self.root / 'lost-reply-exports'
        destination.mkdir()
        source = self.images('save-reply', 1)
        frame = self.native()
        frame.row_col.ChangeValue('1,1')
        self.assertTrue(frame._open_input([str(source)], 0, video=False))

        def native_ready():
            wx.Yield()
            return frame.session.revision > 0

        eventually(native_ready, 'Desktop did not present the source before saving')
        frame.save_format.SetSelection(1)
        frame.choice_output.SetSelection(0)
        native_destination = self.root / 'native-exports'
        native_destination.mkdir()
        with patch.object(frame, '_choose_output_directory', return_value=str(native_destination)):
            frame.save_img(None)

        def native_saved():
            wx.Yield()
            return not frame.session.export_state()['active']

        def images_written(directory):
            result = {}
            for path in directory.rglob('*.png'):
                with Image.open(path) as image:
                    result[path.relative_to(directory)] = image.size
            return result

        eventually(native_saved, 'Desktop save did not finish')
        expected = images_written(native_destination)
        self.assertTrue(expected, frame.session.export_state())
        with self.browser() as browser:
            self.open_web(browser, source, 1)
            self.drop_command_replies(browser, ['export-button', 'export-directory'])
            browser.evaluate("el('output_directory').value='';el('save_format').value='1';el('choice_output').value='0';el('save').click();void 0")
            eventually(lambda: browser.evaluate("el('picker').open&&pickerPurpose==='export'"), 'Save did not open directory selection')
            browser.evaluate('browse(' + json.dumps(str(destination)) + ')')
            browser.evaluate("el('useDir').click();void 0")
            eventually(lambda: browser.evaluate("!el('picker').open&&el('saveProgress').title===uiText('Save: success')"),
                       'Save did not finish and close the directory selector')
            self.assertEqual(images_written(destination), expected)
            self.assertEqual(browser.evaluate('window.lostReplies'), {'export-button': 1, 'export-directory': 1})
            self.assertIsNone(browser.evaluate('pendingExport'))

    def test_failed_and_undelivered_commands_are_not_replayed(self):
        with self.browser() as browser:
            self.open_web(browser, self.images('failed-command', 3), 3)
            self.drop_command_replies(browser, ['open'])
            result = browser.evaluate("""(async()=>{
                let error=null;try{await command('open',{paths:[],settings:values()})}catch(e){error=e.message}
                const send=fetch;let nextWrites=0;
                window.fetch=(url,options)=>{
                    if(url==='/command'&&options.headers['X-Viewer-Action']==='next'){
                        ++nextWrites;return Promise.reject(new TypeError('Next request not delivered'));
                    }
                    return send(url,options);
                };
                let nextError=null;try{await command('next')}catch(e){nextError=e.message}
                return {error,nextError,nextWrites,page:Number(el('page').value)};
            })()""")
            self.assertTrue(result['error'])
            self.assertNotIn('reply lost', result['error'])
            self.assertEqual(result['nextError'], 'Next request not delivered')
            self.assertEqual(result['nextWrites'], 1)
            self.assertEqual(result['page'], 1)
            self.assertEqual(browser.evaluate('window.lostReplies'), {'open': 1})

    def test_lost_reply_waits_for_an_in_progress_command_without_resubmitting(self):
        from threading import Event

        release, entered = Event(), Event()
        original = BrowserSession.handle

        def delayed(session, data, **kwargs):
            if data.get('action') == 'next':
                entered.set()
                if not release.wait(15):
                    raise RuntimeError('Test did not release the next-page command')
            return original(session, data, **kwargs)

        with self.browser() as browser:
            self.open_web(browser, self.images('pending-command', 3), 3)
            with patch.object(BrowserSession, 'handle', delayed):
                try:
                    browser.evaluate("""const send=fetch;window.nextWrites=0;window.pendingReceipts=0;
                        window.fetch=async(url,options)=>{
                            if(url==='/command'&&options.headers['X-Viewer-Action']==='next'){
                                ++window.nextWrites;
                                send(url,options).then(response=>response.text()).catch(()=>{});
                                for(;;){
                                    const receipt=await send('/command-result',{method:'POST',
                                        headers:{...headers,'Content-Type':'application/json'},
                                        body:JSON.stringify({id:options.headers['X-Viewer-Command']})});
                                    if(receipt.headers.get('X-Viewer-Command-State')==='pending')break;
                                    await new Promise(resolve=>setTimeout(resolve,20));
                                }
                                throw new TypeError('Connection lost while next was executing');
                            }
                            const response=await send(url,options);
                            if(url==='/command-result'&&response.headers.get('X-Viewer-Command-State')==='pending')
                                ++window.pendingReceipts;
                            return response;
                        };
                        el('next').click();void 0""")
                    eventually(lambda: browser.evaluate('window.pendingReceipts>0'), 'Pending command was not polled')
                    self.assertTrue(entered.is_set())
                    self.assertEqual(browser.evaluate("Number(el('page').value)"), 1)
                    release.set()
                    eventually(lambda: browser.evaluate("Number(el('page').value)===2"), 'Completed page was not presented')
                    self.assertEqual(browser.evaluate('window.nextWrites'), 1)
                finally:
                    release.set()

    def test_stationary_pixel_sample_recovers_after_a_temporary_failure(self):
        source = self.images('pixel-retry', 1)
        with self.browser() as browser:
            self.open_web(browser, source, 1)
            browser.evaluate("""const viewerFetch=fetch;
                window.pixelRequests=[];
                fetch=(path,options)=>{
                    if(typeof path==='string'&&path.startsWith('/pixel/')){
                        window.pixelRequests.push(path);
                        if(window.pixelRequests.length===1)
                            return Promise.reject(new TypeError('Temporary pixel transport error'));
                    }
                    return viewerFetch(path,options);
                };
                const rect=surface.getBoundingClientRect();
                surface.dispatchEvent(new PointerEvent('pointermove',{
                    clientX:rect.left+1,clientY:rect.top+1,bubbles:true}));
                void 0""")
            eventually(lambda: browser.evaluate('lastPixelSample!==null'),
                       'Stationary pointer did not recover its pixel sample')
            paths = browser.evaluate('window.pixelRequests')
            self.assertGreaterEqual(len(paths), 2)
            self.assertEqual(paths[0], paths[1])
            self.assertTrue(browser.evaluate("el('mode').title.includes('/(')"))

    def test_cache_policy_recovers_without_another_settings_edit(self):
        with self.browser() as browser:
            browser.evaluate("""window.cacheReads=0;
                const viewerRequest=request;
                request=(path,data)=>{
                    if(path==='/command'&&data.action==='cache-policy'){
                        ++window.cacheReads;
                        if(window.cacheReads===1)
                            return Promise.reject(new TypeError('Temporary policy transport error'));
                    }
                    return viewerRequest(path,data);
                };
                el('cache_save_format').value='2';
                el('cache_save_format').dispatchEvent(new Event('input',{bubbles:true}));
                void 0""")
            eventually(lambda: browser.evaluate('window.cacheReads>1&&cachePolicyResult?.auto'),
                       'Cache policy did not recover without another edit')
            self.assertTrue(browser.evaluate("!el('cache_format_result').hidden"))
            self.assertFalse(browser.evaluate("el('cache_format_result').textContent.includes('Temporary')"))

    def test_index_batch_recovers_from_temporary_http_failures(self):
        source = self.images('index-retry', 60)
        with self.browser() as browser:
            self.open_web(browser, source, 60)
            self.open_index(browser)
            browser.evaluate("""window.batchAttempts=0;
                const viewerFetch=fetch;
                fetch=(path,options)=>{
                    if(path==='/index'&&options?.body){
                        const data=JSON.parse(options.body);
                        if(Number.isInteger(data.offset)&&!data.search){
                            ++window.batchAttempts;
                            if(window.batchAttempts<=2)
                                return Promise.resolve(new Response('Temporary index failure',
                                    {status:window.batchAttempts===1?408:429}));
                        }
                    }
                    return viewerFetch(path,options);
                };
                indexRows.batches.clear();
                indexRows.initial.rows=[];
                scheduleIndexPaint();void 0""")
            eventually(lambda: browser.evaluate('window.batchAttempts>=3&&indexRows.batches.size>0'),
                       'Temporary HTTP failure permanently disabled index rows')
            self.assertFalse(browser.evaluate('Boolean(indexRows.failed)'))
            self.assertFalse(browser.evaluate("el('indexStatus').textContent.includes('Temporary')"))

    def test_index_identifier_normalizes_to_the_selected_row_in_both_clients(self):
        frame = self.native()
        source = self.images('identifier-source', 8)
        frame._open_input([str(source)], 0, video=False)
        frame.index_table_gui(None)
        native = frame.indextablegui
        with self.browser() as browser:
            self.open_web(browser, source, 8)
            self.open_index(browser)
            for value in ('999', '-2', 'invalid', '', ' 03 '):
                with self.subTest(value=value):
                    native.row_id.SetValue(value)
                    native._go_to_row_id(None)
                    browser.evaluate("""el('offset').focus();el('offset').value=""" + json.dumps(value) + """;
                        el('offset').dispatchEvent(new KeyboardEvent('keydown',
                            {key:'Enter',bubbles:true,cancelable:true}));void 0""")
                    expected = native.row_id.GetValue()
                    selection = [int(expected) - 1, expected]
                    eventually(lambda selection=selection: browser.evaluate("[indexSelection?.index,el('offset').value]") == selection,
                               'Browser did not select the requested index row')
                    self.assertEqual(browser.evaluate("el('offset').value"), expected)

    def test_index_probe_recovers_after_timeout_and_rate_limit(self):
        source = self.images('probe-retry', 8)
        with self.browser() as browser:
            self.open_web(browser, source, 8)
            self.open_index(browser)
            eventually(lambda: browser.evaluate("indexTable.tBodies[0].querySelector('[data-row]')!==null"),
                       'Index rows were not painted')
            browser.evaluate("""window.probeAttempts=0;
                const viewerFetch=fetch;
                fetch=(path,options)=>{
                    if(path==='/index'&&options?.body&&JSON.parse(options.body).probe_rows){
                        ++window.probeAttempts;
                        if(window.probeAttempts<=2)return Promise.resolve(new Response('Temporary probe failure',
                            {status:window.probeAttempts===1?408:429}));
                    }
                    return viewerFetch(path,options);
                };void 0""")
            eventually(lambda: browser.evaluate('window.probeAttempts>=3&&!indexRows.probing'),
                       'A temporary cache probe failure disabled subsequent updates')
            self.assertFalse(browser.evaluate('indexRows.failed'))

    def test_settings_choices_and_buttons_match_in_every_language(self):
        from mulimgviewer.desktop.ui import localization

        frame = self.native()
        original_language = localization.current_language()
        self.addCleanup(localization.set_language, original_language)
        aliases = {name: widget for widget, name in CONTROL_NAMES.items()}
        layout = json.loads((PACKAGE / 'browser/ui/layouts/main_gui.json').read_text(encoding='utf-8'))

        def label_names(node):
            if node['kind'] == 'label' and node['label']:
                yield node['name']
            for child in node['children']:
                yield from label_names(child)

        captions = [name for pane in layout['panes'] for name in label_names(pane['content'])]
        with self.browser() as browser:
            names = browser.evaluate("[...inputs].filter(([,field])=>field.input.tagName==='SELECT').map(([name])=>name)")
            buttons = browser.evaluate("[...el('fields').querySelectorAll('button')].map(node=>node.id)")
            checks = browser.evaluate("[...inputs].filter(([,field])=>field.input.type==='checkbox'&&field.input.closest('label')).map(([name])=>name)")
            menus = browser.evaluate("[...el('menus').querySelectorAll('button[id]')].map(node=>node.id)")
            # The initial cache policy arrives asynchronously and replaces
            # the generic checkbox captions with their effective values.
            eventually(lambda: browser.evaluate('cachePolicyResult!==null'),
                       'Initial cache policy did not arrive')
            for code in LANGUAGE_INFO:
                with self.subTest(language=code):
                    localization.set_language(code)
                    browser.evaluate('language(' + json.dumps(code) + ')')
                    expected = {name: [label.strip() for label in getattr(frame, aliases.get(name, name)).GetStrings()]
                                for name in names}
                    actual = browser.evaluate("Object.fromEntries([...inputs].filter(([name])=>" + json.dumps(names) +
                                              ".includes(name)).map(([name,{input}])=>[name,[...input.options].map(option=>option.text)]))")
                    self.assertEqual(actual, expected)
                    expected_buttons = {name: getattr(frame, name).GetLabelText() for name in buttons}
                    actual_buttons = browser.evaluate('Object.fromEntries(' + json.dumps(buttons) +
                                                      '.map(name=>[name,el(name).textContent]))')
                    self.assertEqual(actual_buttons, expected_buttons)
                    expected_captions = {name: getattr(frame, name).GetLabelText().strip() for name in captions}
                    actual_captions = browser.evaluate('Object.fromEntries(' + json.dumps(captions) +
                                                       '.map(name=>[name,el(name).textContent.trim()]))')
                    self.assertEqual(actual_captions, expected_captions)
                    expected_checks = {name: getattr(frame, aliases.get(name, name)).GetLabelText().strip()
                                       for name in checks}
                    actual_checks = browser.evaluate('Object.fromEntries(' + json.dumps(checks) +
                                                     ".map(name=>[name,el(name).closest('label').textContent.trim()]))")
                    self.assertEqual(actual_checks, expected_checks)
                    expected_menus = {name: getattr(frame, name).GetItemLabelText() for name in menus}
                    actual_menus = browser.evaluate('Object.fromEntries(' + json.dumps(menus) +
                                                    ".map(name=>[name,el(name).querySelector('.menu-caption').textContent]))")
                    self.assertEqual(actual_menus, expected_menus)
                    self.assertEqual(browser.evaluate("el('up').title"), localization.tr('Parent folder'))
                    self.assertEqual(browser.evaluate("el('up').getAttribute('aria-label')"),
                                     localization.tr('Parent folder'))
                    self.assertEqual(browser.evaluate("el('locations').getAttribute('aria-label')"),
                                     localization.tr('Locations'))
                    for name in ('layout_vertical_label', 'addfunc'):
                        self.assertEqual(browser.evaluate(f"el('{name}').title"),
                                         getattr(frame, name).GetToolTipText())
                    self.assertEqual(browser.evaluate("el('aboutClose').title"),
                                     localization.tr('Close this window (Esc).'))
                    access = ['choice_input_mode', 'output_directory', 'customfunc_choice', 'title_rename_text',
                              'func_layout_vertical', 'img_vertical', 'one_img_vertical', 'img_unit_vertical',
                              'magnifer_vertical']
                    self.assertEqual(browser.evaluate(json.dumps(access) +
                                     ".map(name=>inputs.get(name).input.getAttribute('aria-label'))"),
                                     [getattr(frame, aliases.get(name, name)).GetName() for name in access])

    def test_source_dialog_labels_and_hints_match_in_every_language(self):
        from mulimgviewer.desktop.ui import localization
        from mulimgviewer.desktop.ui.dialogs.source_selection import PathSelectFrame

        frame = self.native()
        self.addCleanup(localization.set_language, localization.current_language())
        controls = {'#browse': 'browse_button', '#removeLast': 'button_clear_last',
                    '#removeAll': 'button_clear_all', '#load': 'apply_button',
                    '#sources .source-footer button:not([type])': 'cancel_button',
                    '#pathHint': 'source_hint', '#paths': 'paths_text'}
        with self.browser() as browser:
            for video in (False, True):
                native = PathSelectFrame(frame, video=video, paths=['first', 'second'], open_sources=lambda *_: None)
                try:
                    browser.evaluate('el("video_mode").checked=' + json.dumps(video) +
                                     ';command("video-mode",{enabled:' + json.dumps(video) + '}).then(()=>openSources(2))')
                    browser.evaluate("el('paths').value='first\\nsecond';manualPathsChanged()")
                    for code in LANGUAGE_INFO:
                        with self.subTest(video=video, language=code):
                            localization.set_language(code)
                            browser.evaluate('language(' + json.dumps(code) + ')')
                            self.assertEqual(browser.evaluate("el('sourcesTitle').textContent"), native.GetTitle())
                            self.assertEqual(browser.evaluate("el('sourceCount').textContent"), native.source_count.GetLabel())
                            for selector, name in controls.items():
                                with self.subTest(control=name):
                                    control = getattr(native, name)
                                    actual = browser.evaluate('(()=>{const node=document.querySelector(' + json.dumps(selector) +
                                                              ');return {label:node.textContent,tip:node.title}})()')
                                    if name != 'paths_text':
                                        self.assertEqual(actual['label'], control.GetLabelText())
                                    self.assertEqual(actual['tip'], control.GetToolTipText())
                    browser.evaluate("cancelManualSources(new Event('cancel'));controlCommands.then(()=>true)")
                finally:
                    native.Destroy()

    def test_index_dialog_labels_and_hints_match_in_every_language(self):
        from mulimgviewer.desktop.ui import localization

        frame = self.native()
        self.addCleanup(localization.set_language, localization.current_language())
        source = self.images('translated-index', 2)
        frame.row_col.ChangeValue('1,1')
        frame._open_input([str(source)], 0, video=False)
        frame.index_table_gui(None)
        native = frame.indextablegui
        controls = {'prevMatch': 'b_last_txt', 'nextMatch': 'b_next_txt', 'query': 'refresh_button',
                    'xlsx': 'export_button', 'locate': 'locate_main_button', 'jump': 'jump_button',
                    'copySource': 'copy_source_button', 'copyFrame': 'copy_frame_button'}
        with self.browser() as browser:
            self.open_web(browser, source, 2)
            self.open_index(browser)
            for code in LANGUAGE_INFO:
                with self.subTest(language=code):
                    localization.set_language(code)
                    browser.evaluate('language(' + json.dumps(code) + ')')
                    self.assertEqual(browser.evaluate("el('indexSummary').textContent"), native.summary.GetLabelText())
                    self.assertEqual(browser.evaluate("[...el('view').options].map(option=>option.textContent)"),
                                     list(native.view_choice.GetStrings()))
                    for name, attribute in controls.items():
                        with self.subTest(control=name):
                            control = getattr(native, attribute)
                            actual = browser.evaluate('(()=>{const node=el(' + json.dumps(name) +
                                                      ');return {label:node.textContent,tip:node.title}})()')
                            self.assertEqual(actual['label'], control.GetLabelText())
                            self.assertEqual(actual['tip'], control.GetToolTipText())

    def test_save_and_title_controls_enable_the_same_fields(self):
        from itertools import product
        from mulimgviewer.src.image_encoding import SAVE_CONTROL_CONDITIONS

        frame = self.native()
        aliases = {name: widget for widget, name in CONTROL_NAMES.items()}
        title_fields = ['title_down_up', 'title_show_parent', 'title_show_name', 'title_show_suffix',
                        'title_show_prefix', 'title_position', 'title_exif', 'title_show_rename', 'title_rename_text']
        names = list(SAVE_CONTROL_CONDITIONS) + title_fields
        with self.browser() as browser:
            for save_format, pdf_compression, video, title_auto in product(range(3), range(2), (False, True), (False, True)):
                with self.subTest(format=save_format, pdf=pdf_compression, video=video, automatic_title=title_auto):
                    changes = dict(save_format=save_format, pdf_compression=pdf_compression,
                                   video_mode=video, title_auto=title_auto)
                    for name, value in changes.items():
                        field = getattr(frame, aliases.get(name, name))
                        if isinstance(value, bool):
                            field.SetValue(value)
                            event_type = wx.EVT_CHECKBOX.typeId
                        else:
                            field.SetSelection(value)
                            event_type = wx.EVT_CHOICE.typeId
                        event = wx.CommandEvent(event_type, field.GetId())
                        event.SetEventObject(field)
                        field.ProcessWindowEvent(event)
                    browser.evaluate('for(const [name,value] of Object.entries(' + json.dumps(changes) + """)){
                        const field=el(name);
                        if(typeof value==='boolean')field.checked=value;else field.value=value;
                        field.dispatchEvent(new Event('input',{bubbles:true}));
                        field.dispatchEvent(new Event('change',{bubbles:true}));
                    }controlCommands.then(()=>true)""")
                    eventually(lambda video=video: browser.evaluate('displayVideo') == video,
                               'Browser did not present the acknowledged media mode')
                    expected = {name: getattr(frame, aliases.get(name, name)).IsEnabled() for name in names}
                    actual = browser.evaluate('Object.fromEntries(' + json.dumps(names) +
                                              '.map(name=>[name,!el(name).disabled]))')
                    self.assertEqual(actual, expected)

    def test_toolbar_input_mode_survives_an_older_delayed_draft(self):
        with self.browser() as browser:
            browser.evaluate("""const sendPrevious=request;
                request=(path,data)=>{
                 if(path!=='/configuration'||data.action!=='draft')return sendPrevious(path,data);
                 request=sendPrevious;
                 return new Promise(resolve=>window.sendOldDraft=()=>resolve(sendPrevious(path,data)));
                };
                scheduleDraft();void flushDraft()""")
            eventually(lambda: browser.evaluate('Boolean(window.sendOldDraft)'), 'Draft never started')
            browser.evaluate("""el('inputMode').selectedIndex=2;
                for(const name of ['input','change'])el('inputMode').dispatchEvent(new Event(name,{bubbles:true}));
                controlCommands.then(()=>true)""")
            browser.evaluate('window.sendOldDraft();flushDraft().then(()=>true)')
            saved = self.root / 'web-profile' / 'session_config.json'
            document = json.loads(saved.read_text(encoding='utf-8'))
            self.assertEqual(document['output']['choice_input_mode'], 2)

    def test_latest_sidebar_and_section_changes_survive_close(self):
        frame = self.native()
        frame._set_sidebar_preference(480)
        frame._settings_sections()['input_settings_pane'].Collapse(True)
        frame._save_session_configuration()
        native = json.loads((self.root / 'native-profile' / 'session_config.json').read_text(encoding='utf-8'))
        with self.browser() as browser:
            browser.evaluate("""const sendSettings=request;
                request=(path,data)=>path==='/configuration'&&data.action==='draft'?
                    new Promise(resolve=>window.releaseOldDraft=()=>resolve(sendSettings(path,data))):
                    sendSettings(path,data);
                saveSidebarWidth(420);void flushDraft()""")
            eventually(lambda: browser.evaluate('Boolean(window.releaseOldDraft)'), 'First draft never started')
            browser.evaluate("""saveSidebarWidth(480);
                document.querySelector('details[data-section="input_settings_pane"]').open=false;
                window.dispatchEvent(new PageTransitionEvent('pagehide'));void 0""")
            saved = self.root / 'web-profile' / 'session_config.json'

            def final_layout():
                if not saved.is_file():
                    return None
                result = json.loads(saved.read_text(encoding='utf-8'))
                if result['window_state'].get('sidebar_width_dip') == 480:
                    return result

            eventually(final_layout, 'Closing the browser lost the layout draft')
            browser.evaluate('window.releaseOldDraft();draftWrites.then(()=>true)')
            result = final_layout()
            self.assertIsNotNone(result)
            self.assertEqual(result['window_state']['sidebar_width_dip'], native['window_state']['sidebar_width_dip'])
            self.assertEqual(result['settings_sections'], native['settings_sections'])

    def test_immediate_configuration_export_captures_the_current_sidebar(self):
        frame = self.native()
        frame._set_sidebar_preference(495)
        native_file = self.root / 'native-layout.json'
        with patch('wx.FileDialog') as factory:
            dialog = factory.return_value.__enter__.return_value
            dialog.ShowModal.return_value = wx.ID_OK
            dialog.GetPath.return_value = str(native_file)
            frame.export_configuration(None)

        web_file = self.root / 'web-layout.json'
        with self.browser() as browser:
            folder = json.dumps(str(self.root))
            browser.evaluate("""const sendSettings=request;
                request=(path,data)=>path==='/configuration'&&data.action==='sidebar-width'?
                    new Promise(()=>{}):sendSettings(path,data);
                draftDelay=20000;saveSidebarWidth(495);showPicker('configuration-export',""" + folder + ')')
            eventually(lambda: browser.evaluate("el('picker').open && Boolean(listing?.path)"),
                       'Configuration export picker did not open')
            browser.evaluate("el('saveName').value='web-layout.json';el('useDir').click();void 0")
            eventually(web_file.is_file, 'Configuration export did not create the file')
            expected = json.loads(native_file.read_text(encoding='utf-8'))['window_state']['sidebar_width_dip']
            actual = json.loads(web_file.read_text(encoding='utf-8'))['window_state']['sidebar_width_dip']
            self.assertEqual(actual, expected)
            self.assertEqual(actual, 495)

    def test_export_filename_enter_saves_configuration_and_index(self):
        from zipfile import ZipFile

        source = self.images('enter-export', 2)
        with self.browser() as browser:
            for purpose, filename in [('configuration-export', 'keyboard.json'), ('index-export', 'keyboard.xlsx')]:
                with self.subTest(purpose=purpose):
                    if purpose == 'index-export':
                        self.open_web(browser, source, 2)
                        self.open_index(browser)
                        browser.evaluate("el('xlsx').click();void 0")
                    else:
                        browser.evaluate("showPicker('configuration-export'," + json.dumps(str(self.root)) + ')')
                    eventually(lambda: browser.evaluate("el('picker').open && Boolean(listing?.path) && !el('useDir').disabled"),
                               'Export picker did not open')
                    browser.evaluate('browse(' + json.dumps(str(self.root)) + ')')
                    browser.evaluate("el('saveName').value=" + json.dumps(filename) + ";el('saveName').focus();"
                                     "el('saveName').dispatchEvent(new Event('input',{bubbles:true}));"
                                     "el('saveName').dispatchEvent(new KeyboardEvent('keydown',"
                                     "{key:'Enter',isComposing:true,bubbles:true,cancelable:true}));void 0")
                    target = self.root / filename
                    self.assertFalse(target.exists(), 'IME confirmation must not export')
                    self.assertTrue(browser.evaluate("el('picker').open"))
                    browser.press_enter()
                    eventually(lambda target=target: target.is_file() and not browser.evaluate("el('picker').open"),
                               'Enter in the filename did not save and close the picker')
                    if purpose == 'configuration-export':
                        self.assertEqual(json.loads(target.read_text(encoding='utf-8'))['output'],
                                         browser.evaluate('values()'))
                    else:
                        # Both clients close the filename dialog before the
                        # background XLSX writer finishes. Wait for its result.
                        exported = (
                            "!indexExportBusy && el('indexStatus').textContent==="
                            "formatMessage('Exported: {path}',{path:" + json.dumps(str(target)) + '})'
                        )
                        eventually(lambda exported=exported: browser.evaluate(exported),
                                   'Index export did not report completion')
                        with ZipFile(target) as workbook:
                            self.assertIn('xl/workbook.xml', workbook.namelist())

    def test_configuration_import_recovers_presentation_without_reimporting(self):
        frame = self.native()
        imported = json.loads((PACKAGE / 'configs/default_config.json').read_text(encoding='utf-8'))
        imported['language'] = 'zh_CN'
        imported['output']['row_col'] = '2,3'
        imported['hotkeys']['next_img'] = 'CTRL+J'
        imported['window_state']['sidebar_width_dip'] = 470
        imported['settings_sections']['input_settings_pane'] = True
        path = self.root / 'import.json'
        write_config(path, imported)
        with patch('wx.FileDialog') as factory:
            dialog = factory.return_value.__enter__.return_value
            dialog.ShowModal.return_value = wx.ID_OK
            dialog.GetPath.return_value = str(path)
            frame.import_configuration(None)

        with self.browser() as browser:
            browser.evaluate("""window.presentationReads={'/language':0,'/preferences':0};
                window.importCount=0;
                const fetchBeforeImport=window.fetch;
                window.fetch=async(url,options)=>{
                    if(url==='/configuration'&&JSON.parse(options.body).action==='import-file'){
                        ++window.importCount;
                        const response=await fetchBeforeImport(url,options);await response.text();
                        throw new TypeError('Import reply lost after commit');
                    }
                    if(url in window.presentationReads&&++window.presentationReads[url]===1){
                        if(url==='/language')return new Response('Temporary language read failure',{status:503});
                        throw new TypeError('Temporary preference read failure');
                    }
                    return fetchBeforeImport(url,options);
                };
                void loadConfig('import-file',""" + json.dumps(str(path)) + """).then(()=>window.importPresented=true)
                    .catch(error=>window.importError=error.message)""")
            eventually(lambda: browser.evaluate('Boolean(window.importPresented||window.importError)'),
                       'Configuration import presentation did not finish')
            self.assertIsNone(browser.evaluate('window.importError'))
            self.assertEqual(browser.evaluate('window.importCount'), 1, 'Recovery must not repeat the import')
            self.assertTrue(all(count >= 2 for count in browser.evaluate('window.presentationReads').values()))
            self.assertEqual(browser.evaluate('values()'), frame._settings_values())
            self.assertEqual(browser.evaluate('currentLanguage'), 'zh_CN')
            self.assertEqual(browser.evaluate('prefs.hotkeys'), frame.hotkeys)
            self.assertEqual(browser.evaluate('prefs.sidebar_width'), frame._sidebar_preferred_dip)
            self.assertEqual(browser.evaluate("document.querySelector('details[data-section=\"input_settings_pane\"]').open"),
                             not frame._settings_sections()['input_settings_pane'].IsCollapsed())
            self.assertFalse(browser.evaluate("document.querySelector('main').inert || applyingConfiguration"))

    def test_power_tooltip_retains_last_sample_and_retries_after_failure(self):
        with self.browser() as browser:
            browser.evaluate("""window.tooltipReads=0;
                const viewerFetch=fetch;
                fetch=(url,options)=>{
                    if(url!=='/power-tooltip')return viewerFetch(url,options);
                    const number=++window.tooltipReads;
                    if(number===1)return Promise.resolve(new Response(JSON.stringify({sequence:1,text:'First sample'})));
                    if(number===2)return Promise.resolve(new Response('',{status:503}));
                    if(number===3)return new Promise(resolve=>window.releaseSample=()=>resolve(
                        new Response(JSON.stringify({sequence:2,text:'Recovered sample'}))));
                    return viewerFetch(url,options);
                };
                const field=el('power_mode');
                field.closest('details').open=true;
                field.scrollIntoView({block:'center'});
                field.focus();void 0""")
            eventually(lambda: browser.evaluate('Boolean(window.releaseSample)'), 'Tooltip did not retry')
            self.assertTrue(browser.evaluate("!el('powerTip').hidden&&el('powerTip').textContent==='First sample'"))
            browser.evaluate('window.releaseSample();void 0')
            eventually(lambda: browser.evaluate("!el('powerTip').hidden&&el('powerTip').textContent==='Recovered sample'"),
                       'Tooltip did not display the recovered sample')

    def test_large_unsaved_draft_is_flushed_before_browser_close(self):
        with self.browser() as browser:
            browser.evaluate("""const requestWithoutDelay=request;
                request=(path,data)=>path==='/configuration'&&data.action==='draft'?
                    new Promise((resolve,reject)=>{
                        window.releaseDraft=()=>resolve(requestWithoutDelay(path,data));
                        window.rejectDraft=()=>reject(new Error('Temporary draft failure'));
                    }):requestWithoutDelay(path,data);
                const title=el('title_rename_text');
                title.value=String.fromCodePoint(0x56fe).repeat(22500);
                title.dispatchEvent(new Event('input',{bubbles:true}));void 0""")
            try_close = """window.dispatchEvent(new Event('beforeunload',{cancelable:true}))"""
            self.assertFalse(browser.evaluate(try_close))
            eventually(lambda: browser.evaluate('Boolean(window.releaseDraft)'), 'Draft did not start saving')
            self.assertFalse(browser.evaluate(try_close))
            browser.evaluate('window.firstAttempt=window.releaseDraft;window.rejectDraft()')
            eventually(lambda: browser.evaluate('Boolean(failedDraft)'), 'Draft failure was lost')
            self.assertFalse(browser.evaluate(try_close))
            eventually(lambda: browser.evaluate('window.releaseDraft!==window.firstAttempt'), 'Draft was not retried')
            browser.evaluate('window.releaseDraft()')
            eventually(lambda: browser.evaluate('pendingDraft===null'), 'Draft did not finish saving')
            self.assertTrue(browser.evaluate(try_close))
            saved = self.root / 'web-profile' / 'session_config.json'
            self.assertEqual(json.loads(saved.read_text(encoding='utf-8'))['output']['title_rename_text'],
                             '\u56fe' * 22500)

    def test_concurrent_dialog_prompts_are_presented_in_order(self):
        with self.browser() as browser:
            browser.evaluate("""window.dialogAnswers=[];
                showViewerMessage('First message','First').then(answer=>dialogAnswers.push(answer));
                showViewerMessage('Second message','Second','Export').then(answer=>dialogAnswers.push(answer));
                void 0""")
            self.assertEqual(browser.evaluate("el('viewerMessageTitle').textContent"), 'First message')
            self.assertEqual(browser.evaluate('dialogAnswers'), [])
            browser.evaluate("el('viewerMessageDismiss').click()")
            eventually(lambda: browser.evaluate("el('viewerMessage').open && el('viewerMessageTitle').textContent==='Second message'"),
                       'Second prompt was lost')
            self.assertEqual(browser.evaluate('dialogAnswers'), [False])
            browser.evaluate("el('viewerMessageConfirm').click()")
            eventually(lambda: browser.evaluate('dialogAnswers.length===2'), 'Second prompt did not complete')
            self.assertEqual(browser.evaluate('dialogAnswers'), [False, True])

    def test_composing_escape_keeps_source_and_new_folder_editors_open(self):
        with self.browser() as browser:
            browser.evaluate("openSources(2)")
            eventually(lambda: browser.evaluate("el('sources').open"), 'Source editor did not open')
            browser.evaluate("""window.sendEscape=(id,isComposing)=>el(id).dispatchEvent(
                new KeyboardEvent('keydown',{key:'Escape',isComposing,bubbles:true,cancelable:true}));
                el('paths').value='draft path';void 0""")
            browser.evaluate("sendEscape('paths',true)")
            self.assertTrue(browser.evaluate("el('sources').open && el('paths').value==='draft path'"))
            browser.evaluate("sendEscape('paths',false)")
            self.assertFalse(browser.evaluate("el('sources').open"))
            browser.evaluate("showPicker('output',"+json.dumps(str(self.root))+")")
            eventually(lambda: browser.evaluate("el('picker').open&&!el('newFolder').disabled"),
                       'Folder picker did not finish opening')
            browser.evaluate("el('newFolder').click();el('newFolderName').value='draft folder';void 0")
            browser.evaluate("sendEscape('newFolderName',true)")
            self.assertTrue(browser.evaluate("!el('newFolderForm').hidden&&el('newFolderName').value==='draft folder'"))
            browser.evaluate("sendEscape('newFolderName',false)")
            self.assertTrue(browser.evaluate("el('newFolderForm').hidden&&el('picker').open"))

    def test_rapid_next_match_activations_are_both_applied(self):
        frame = self.native()
        source = self.images('search-source', 8)
        frame._open_input([str(source)], 0, video=False)
        frame.index_table_gui(None)
        native = frame.indextablegui
        native.m_search_txt.SetValue('.png')
        native.search_txt(None)
        def native_matches():
            wx.YieldIfNeeded()
            return len(native.id_list) > 2
        eventually(native_matches, 'Desktop search did not return')
        native.next_txt(None)
        native.next_txt(None)
        with self.browser() as browser:
            self.open_web(browser, source, 8)
            self.open_index(browser)
            browser.evaluate("el('indexSearch').value='.png';el('indexFind').click()")
            eventually(lambda: browser.evaluate('indexMatches.length>2 && activeIndexSearch===null'),
                       'Browser search did not return')
            browser.evaluate("""const viewerIndexFetch=indexFetch;
                indexFetch=data=>data.validate_context?
                    new Promise(resolve=>window.releaseValidation=()=>resolve(viewerIndexFetch(data))):
                    viewerIndexFetch(data);
                el('nextMatch').click();el('nextMatch').click();window.releaseValidation();void 0""")
            eventually(lambda: browser.evaluate('!indexRows.pendingMatch'), 'Match validation did not finish')
            self.assertEqual(browser.evaluate('matchPosition'), native.id)
            self.assertEqual(native.id, 2)

    def test_stale_workbook_does_not_prompt_for_overwrite(self):
        frame = self.native()
        source = self.images('first-source', 8)
        replacement = self.images('replacement', 1)
        existing = self.root / 'existing.xlsx'
        existing.write_bytes(b'existing workbook')
        frame._open_input([str(source)], 0, video=False)
        frame.index_table_gui(None)
        index = frame.indextablegui
        frame._open_input([str(replacement)], 0, video=False)
        def late_collision(*args, **kwargs):
            raise FileExistsError(existing)
        with patch('mulimgviewer.desktop.ui.dialogs.index_table.confirm_file_replacement') as confirmation:
            index._begin_export(late_collision, existing, overwrite=False)
            def desktop_export_completed():
                wx.YieldIfNeeded()
                return index.export_button.IsEnabled()
            eventually(desktop_export_completed, 'Desktop did not finish the export')
            confirmation.assert_not_called()

        with self.browser() as browser:
            self.open_web(browser, source, 8)
            self.open_index(browser)
            payload = json.dumps({'directory': str(self.root), 'name': existing.name})
            browser.evaluate("""const viewerIndexFetch=indexFetch;
                indexFetch=data=>data.save_workbook&&!data.overwrite?
                    new Promise(resolve=>window.releaseExport=()=>resolve(new Response(
                        JSON.stringify({exists:true,path:data.name})))):viewerIndexFetch(data);
                void submitIndexWorkbook({...""" + payload + ', view:indexRows.view, context:indexContext})')
            eventually(lambda: browser.evaluate('Boolean(window.releaseExport)'), 'Export was not started')
            self.open_web(browser, replacement, 1)
            browser.evaluate('window.releaseExport()')
            eventually(lambda: browser.evaluate("el('viewerMessage').open || !indexExportBusy"),
                       'Browser did not finish the export')
            self.assertFalse(browser.evaluate("el('viewerMessage').open"))
            self.assertTrue(browser.evaluate("el('indexStatus').textContent.startsWith('Export failed:')"))
            self.assertEqual(existing.read_bytes(), b'existing workbook')

    def test_expanded_sidebar_and_index_fit_narrow_widths_and_translated_headers(self):
        with self.browser() as browser:
            self.open_web(browser, self.images('layout', 2), 2)
            browser.evaluate("el('expand').click();el('choice_output').selectedIndex=6;"
                             "el('choice_output').dispatchEvent(new Event('change',{bubbles:true}))")
            for language in ('en', 'de'):
                browser.evaluate('language(' + json.dumps(language) + ')')
                for width in (160, 290, 420):
                    with self.subTest(language=language, width=width):
                        browser.evaluate(f'setSidebarWidth({width})')
                        self.assertLessEqual(browser.evaluate('settingsSidebar.scrollWidth-settingsSidebar.clientWidth'), 1)
                        self.assertTrue(browser.evaluate("""(()=>{
                            const choice=el('choice_output'), short=el('image_interp');
                            return short.clientWidth>=100 && choice.title.includes(choice.selectedOptions[0].text)
                                && choice.title.includes(uiText(inputs.get('choice_output').hint));
                        })()"""))

            browser.evaluate("language('en')")
            self.open_index(browser)
            for view in (2, 0):
                if view == 0:
                    browser.evaluate("el('view').value='0';el('view').dispatchEvent(new Event('change'))")
                    eventually(lambda: browser.evaluate('indexRows.view===0'), 'Sources view did not open')
                self.assertEqual(browser.evaluate("""[...indexTable.tHead.rows[0].cells]
                    .filter(th=>th.scrollWidth>th.clientWidth+1).map(th=>th.textContent)"""), [])
            self.assertTrue(browser.evaluate("""(()=>{
                const input=el('indexSearch'), style=getComputedStyle(input);
                const ctx=document.createElement('canvas').getContext('2d');
                ctx.font=style.font;
                // Text inputs can report clientWidth for the inner editor.
                // Measure the border box and subtract the insets exactly once.
                const content=input.getBoundingClientRect().width-
                    parseFloat(style.borderLeftWidth)-parseFloat(style.borderRightWidth)-
                    parseFloat(style.paddingLeft)-parseFloat(style.paddingRight);
                return input.title===input.placeholder &&
                    content>=ctx.measureText(input.placeholder).width &&
                    el('offset').getBoundingClientRect().top>el('pathDetails').getBoundingClientRect().bottom;
            })()"""))
            width = browser.evaluate("""indexTable.querySelector('.index-column-handle').dispatchEvent(
                new KeyboardEvent('keydown',{key:'ArrowLeft',bubbles:true}));indexRows.widths[0]""")
            browser.evaluate("language('de')")
            self.assertEqual(browser.evaluate('indexRows.widths[0]'), width)
